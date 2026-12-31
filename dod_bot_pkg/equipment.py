"""Autonomous Equipment Scoring, Identification & Inventory Manager for Dawn of Demise (Python 3.10+ stdlib only).

Part B:
1. Scores items from `item_stats` (identify data): AC, core stats, hitroll,
   damroll, hp, and resource (mana/bp/psi/mv), weighted by class and level.
   Enforces class, alignment, and level restrictions from "Special properties"
   and help text; never equips restricted items.
2. Auto-equips verified upgrades (`wear`, `wield`, `hold`), keeping the old piece
   until the new piece is confirmed worn. Handles the 20-item carry limit and
   weight limit (`carrying(N/20)` / `Weight: X (max Y)`): buys/uses bags, stores
   spare gear, sells junk at shops, and maintains `gear_want_list` from
   `mob_drops` and `shop_items`.
3. Identifies new items with `cast 'identify'` only when resources allow
   (including Vampire/Demon `bp` buffer); otherwise uses `examine`, `compare`,
   and `value`. Unidentified items are flagged and never guessed.
4. Logs unrecognized output lines to `unknown_lines`.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import find_shortest_path
from dod_bot_pkg.parser import parse_container_contents, parse_corpse_contents, strip_ansi
from dod_bot_pkg.supplies import (
    SHOP_BUY_CONFIRM_RE,
    SHOP_BUY_REFUSE_RE,
    execute_buy_exact,
    normalize_currency_to_copper,
)
from dod_bot_pkg.survival import (
    SurvivalPlanner,
    is_burnable_light_name,
    is_permanent_light_name,
)

logger = logging.getLogger("dod_equipment")

CARRY_COUNT_RE = re.compile(r"carrying\s*\(\s*(\d+)\s*/\s*(\d+)\s*\)", re.IGNORECASE)
CARRY_PLAIN_RE = re.compile(r"carrying\s+(\d+)\s*/\s*(\d+)\s*(?:items)?", re.IGNORECASE)
WEIGHT_LIMIT_RE = re.compile(
    r"weight\s*:\s*(\d+)\s*(?:\(\s*max\s*(\d+)\s*\)|/\s*(\d+))", re.IGNORECASE
)
EQUIP_SLOT_LINE_RE = re.compile(r"^<([^>]+)>\s+(.+)$")

EQUIP_SUCCESS_HINTS = (
    "you wear",
    "you wield",
    "you dual",
    "you hold",
    "you slide",
    "you put",
    "you light",
    "you strap",
    "you clasp",
    "around your",
    "on your",
)

BAG_KEYWORDS = ("bag", "backpack", "sack", "pouch", "satchel", "pack", "chest")
PROTECTED_KEEP_KEYWORDS = (
    "waterskin",
    "canteen",
    "skin",
    "bottle",
    "flask",
    "key",
    "bread",
    "herring",
    "steak",
    "berry",
    "ration",
    "apple",
    "pear",
    "haggis",
    "mushroom",
)

PAIRED_EQUIP_SLOTS: tuple[str, ...] = ("finger", "neck", "wrist", "ears", "ankle")

_TOO_HEAVY_RE = re.compile(
    r"\b(?:too\s+heavy\s+for\s+you(?:\s+to\s+wield)?|not\s+strong\s+enough|"
    r"lack\s+the\s+strength|can'?t\s+wield\s+something\s+that\s+heavy|"
    r"it\s+is\s+too\s+heavy)\b",
    re.IGNORECASE,
)
_TWO_HANDED_RE = re.compile(
    r"\b(?:two[- ]?handed|2[- ]?handed|two\s+hands)\b",
    re.IGNORECASE,
)
_EQUIP_DURABILITY_TAG_RE = re.compile(
    r"\(\s*(?:in\s+(?:badly\s+damaged|damaged|broken|tattered|poor|bad|awful|critical|(?:great\s+|dire\s+)?need\s+of\s+repair|scraps)\s*(?:condition)?|"
    r"badly\s+damaged|damaged|broken|tattered|cracked|frayed|chipped|rusted|dented|shattered|worn\s+out|badly\s+worn|worthless|almost\s+broken|(?:in\s+(?:great\s+|dire\s+)?)?need\s+of\s+repair|needs\s+repair)\s*\)"
    r"|\bcondition\s*:\s*(?:poor|bad|awful|broken|damaged|critical|needs\s+repair|badly\s+worn|worthless|almost\s+broken|(?:in\s+(?:great\s+|dire\s+)?)?need\s+of\s+repair)\b",
    re.IGNORECASE,
)
REPAIR_SEVERE_RE = re.compile(
    r"(?:great\s+need|dire\s+need|badly\s+worn|worthless|almost\s+broken|in\s+scraps|badly\s+damaged|broken|critical)",
    re.IGNORECASE,
)
PICKUP_CONFIRM_RE = re.compile(
    r"^\s*(?:you\s+get|you\s+pick\s+up|you\s+take|you\s+retrieve)\b",
    re.IGNORECASE | re.MULTILINE,
)
REPAIR_CONFIRM_RE = re.compile(
    r"\b(?:repairs?\s+(?:(?:all\s+of\s+)?your|the|a|an)\b|repairs?\s+it\b|"
    r"mends?\s+(?:your|the|a|an)\b|fixes?\s+(?:your|the|a|an)\b|"
    r"(?:you|he|she)\s+(?:repair|repairs|mend|mends|fix|fixes)\s+(?:your|the|a|an)\b|"
    r"good as new|fully repaired|successfully repaired|restored to (?:good|full|working) condition)\b",
    re.IGNORECASE,
)
_EQUIP_CONDITION_PREFIX_RE = re.compile(
    r"^(?:\(\s*(?:in\s+[A-Za-z][A-Za-z ]+\s+(?:condition|repair)|(?:in\s+)?(?:(?:great|dire)\s+)?need\s+of\s+repair|badly\s+worn|worthless|almost\s+broken|in\s+scraps|worn\s+out|glowing|humming|magic|magical|evil|good|neutral|invis|cursed|blessed|bless|sanctified|dispelled)\s*\)\s*)+",
    re.IGNORECASE,
)
_EQUIP_PCT_CONDITION_RE = re.compile(r"\[\s*(\d{1,3})\s*%\s*(?:cond|condition|durability)?\s*\]", re.IGNORECASE)
_COMBAT_GEAR_DURABILITY_RE = re.compile(
    r"^your\s+[a-z0-9'\" -]+?\s+(?:is\s+(?:badly\s+damaged|damaged|badly\s+worn|worthless|almost\s+broken|falling\s+apart|wearing\s+out|about\s+to\s+break|in\s+(?:(?:great|dire)\s+)?need\s+of\s+repair|in\s+scraps)|"
    r"breaks(?:\s+into\s+pieces)?|shatters|is\s+scrapped|needs\s+(?:to\s+be\s+)?repair(?:ed)?)\b"
    r"|\b(?:your\s+equipment|your\s+armor|your\s+weapon)\s+needs\s+(?:immediate\s+)?repair\b",
    re.IGNORECASE,
)

_PERMANENT_UNWEARABLE_RE = re.compile(
    r"(?:you\s+are\s+zapped|zapped\s+by|wrong\s+alignment|anti[-_ ]?good|anti[-_ ]?evil|"
    r"anti[-_ ]?neutral|only\s+usable\s+by|not\s+for\s+your\s+class|your\s+class\s+cannot|"
    r"your\s+race\s+cannot|wrong\s+race|not\s+meant\s+for\s+mortals|"
    r"you\s+must\s+be\s+level\s+\d+\s+to\s+use|won't\s+fit\s+overtop|"
    r"not\s+the\s+right\s+size|too\s+small|too\s+large|wrong\s+size|"
    r"doesn't\s+fit|does\s+not\s+fit|unwearable|"
    r"you\s+(?:can't|cannot)\s+(?:wear|wield|hold|use)\s+that\s*[.!]?$)",
    re.IGNORECASE,
)
_NODROP_RESPONSE_RE = re.compile(
    r"\b(?:can't\s+let\s+go|cannot\s+let\s+go|you\s+(?:can't|cannot)\s+drop|"
    r"it\s+is\s+cursed|curse\s+prevents|nodrop|no[-_ ]?drop)\b",
    re.IGNORECASE,
)
_WORTH_ALIGN_RE = re.compile(r"\bAlignment\s*:\s*([+-]?\d+)", re.IGNORECASE)
_WORTH_HITROLL_RE = re.compile(r"\bHit(?:roll)?\s*:\s*([+-]?\d+)", re.IGNORECASE)
_WORTH_DAMROLL_RE = re.compile(r"\bDam(?:roll)?\s*:\s*([+-]?\d+)", re.IGNORECASE)
_WORTH_ARMOR_RE = re.compile(r"\b(?:Armor(?:\s+Class)?|AC)\s*:\s*([+-]?\d+)", re.IGNORECASE)

SHOP_SELL_CONFIRM_RE = re.compile(
    r"\b(?:you\s+sell|gives\s+you|hands\s+you)\b|\bfor\s+\d+\s+(?:copper|silver|electrum|gold|platinum|coins?)\b",
    re.IGNORECASE,
)
SHOP_SELL_REFUSE_RE = re.compile(
    r"\b(?:don't\s+buy|doesn't\s+buy|do\s+not\s+buy|not\s+interested\s+in|won't\s+buy|"
    r"doesn't\s+want|cannot\s+buy|i\s+don't\s+deal\s+in|no\s+interest\s+in)\b",
    re.IGNORECASE,
)
SHOP_LOW_CASH_RE = re.compile(
    r"\b(?:can't\s+afford|cannot\s+afford|don't\s+have\s+enough\s+(?:money|gold|coins|copper|silver|platinum)|"
    r"out\s+of\s+money|no\s+money\s+left)\b",
    re.IGNORECASE,
)

_WEAPON_TYPE_SKILL_MAP: dict[str, tuple[str, ...]] = {
    "short blades": ("short blades", "short blade", "dagger", "dirk", "knife", "stiletto", "pierce", "piercing"),
    "long blades": ("long blades", "long blade", "sword", "longsword", "shortsword", "broadsword", "claymore", "scimitar", "blade"),
    "piercing arms": ("piercing arms", "piercing arm", "spear", "lance", "pike", "polearm", "halberd", "trident", "javelin"),
    "bludgeons": ("bludgeons", "bludgeon", "mace", "club", "hammer", "maul", "morningstar", "warhammer", "staff"),
    "flexible arms": ("flexible arms", "flexible arm", "whip", "flail", "chain"),
    "pugilism": ("pugilism", "hand to hand", "knuckle", "fist"),
    "talonous arms": ("talonous arms", "talonous arm", "talon", "claw"),
    "axes": ("axes", "axe", "battleaxe", "hatchet"),
    "missile weapons": ("missile weapons", "missile", "archery", "bow", "crossbow", "sling"),
}

EQUIP_SLOT_CANON = {
    "about body": "about",
    "around neck": "neck",
    "around wrist": "wrist",
    "used as light": "light",
    "finger": "finger",
    "neck": "neck",
    "body": "body",
    "torso": "body",
    "head": "head",
    "legs": "legs",
    "feet": "feet",
    "hands": "hands",
    "arms": "arms",
    "shield": "shield",
    "about": "about",
    "waist": "waist",
    "wrist": "wrist",
    "wield": "wield",
    "wielded": "wield",
    "dual wield": "dual_wield",
    "dual_wield": "dual_wield",
    "dual": "dual_wield",
    "hold": "hold",
    "held": "hold",
    "light": "light",
    "ears": "ears",
    "ear": "ears",
    "eyes": "eyes",
    "back": "back",
    "face": "face",
    "ankle": "ankle",
    "ankles": "ankle",
}


def is_gear_durability_warning(line: str, *, context: str = "combat") -> Optional[str]:
    """Detect equipment wear/damage lines without matching mob wound condition text."""
    clean = strip_ansi(line).strip()
    if not clean:
        return None
    if context == "equipment":
        m_tag = _EQUIP_DURABILITY_TAG_RE.search(clean)
        if m_tag:
            return m_tag.group(0).strip()
        m_pct = _EQUIP_PCT_CONDITION_RE.search(clean)
        if m_pct and int(m_pct.group(1)) <= 35:
            return m_pct.group(0).strip()
        m_plain = re.search(
            r"\b(?:needs\s+repair|(?:in\s+(?:great\s+|dire\s+)?)?need\s+of\s+repair|badly\s+worn|worthless|almost\s+broken|in\s+scraps)\b",
            clean,
            re.IGNORECASE,
        )
        if m_plain:
            return m_plain.group(0).strip()
        return None
    m_comb = _COMBAT_GEAR_DURABILITY_RE.search(clean)
    if m_comb:
        return clean
    return None

CASTER_CLASSES = {"mage", "cleric", "necromancer", "psionicist", "druid", "augurer"}
BP_MELEE_CLASSES = {"vampire", "demon"}
ROGUE_CLASSES = {"thief", "assassin", "ranger"}


@dataclass
class ItemEvaluation:
    item_key: Optional[str]
    name: str
    slot: Optional[str]
    identified: bool
    usable: bool
    score: float
    refusal_reason: Optional[str] = None
    breakdown: dict[str, float] = field(default_factory=dict)
    explanation: str = ""


@dataclass
class InventorySnapshot:
    carrying_count: int
    carrying_max: int
    weight_cur: int
    weight_max: Optional[int]
    items: list[dict[str, str]] = field(default_factory=list)


def _split_equipment_classes(class_name: Optional[str]) -> list[str]:
    from dod_bot_pkg.db import split_class_names

    parts = split_class_names(class_name)
    return [p.lower() for p in parts] if parts else ["warrior"]


def _single_class_stat_weights(cls: str, lvl_scale: float) -> dict[str, float]:
    if cls in CASTER_CLASSES:
        return {
            "ac": 1.2,
            "hp": 0.45 * lvl_scale,
            "resource": 0.65 * lvl_scale,
            "hitroll": 1.5,
            "damroll": 1.5,
            "weapon_avg": 1.0,
            "strength": 1.0,
            "dexterity": 2.0,
            "constitution": 2.5,
            "intelligence": 5.0 if cls in ("mage", "necromancer", "psionicist", "augurer") else 2.5,
            "wisdom": 5.0 if cls in ("cleric", "druid") else 2.5,
            "charisma": 1.0,
            "luck": 2.0,
        }
    if cls in BP_MELEE_CLASSES:
        return {
            "ac": 1.5,
            "hp": 0.55 * lvl_scale,
            "resource": 0.80 * lvl_scale,
            "hitroll": 4.2 * lvl_scale,
            "damroll": 5.0 * lvl_scale,
            "weapon_avg": 3.5 * lvl_scale,
            "strength": 4.0,
            "dexterity": 3.5,
            "constitution": 3.5,
            "intelligence": 1.5,
            "wisdom": 1.0,
            "charisma": 0.8,
            "luck": 2.0,
        }
    if cls in ROGUE_CLASSES:
        return {
            "ac": 1.3,
            "hp": 0.45 * lvl_scale,
            "resource": 0.25,
            "hitroll": 4.5 * lvl_scale,
            "damroll": 4.8 * lvl_scale,
            "weapon_avg": 3.5 * lvl_scale,
            "strength": 3.0,
            "dexterity": 5.0,
            "constitution": 3.0,
            "intelligence": 1.5,
            "wisdom": 1.0,
            "charisma": 1.0,
            "luck": 3.0,
        }
    return {
        "ac": 1.6,
        "hp": 0.6 * lvl_scale,
        "resource": 0.2,
        "hitroll": 4.5 * lvl_scale,
        "damroll": 5.2 * lvl_scale,
        "weapon_avg": 3.8 * lvl_scale,
        "strength": 4.8,
        "dexterity": 3.0,
        "constitution": 4.5,
        "intelligence": 0.8,
        "wisdom": 1.2,
        "charisma": 0.8,
        "luck": 2.0,
    }


def get_class_stat_weights(
    class_name: Optional[str],
    level: Optional[int] = None,
    *,
    overrides: Optional[dict[str, float]] = None,
) -> dict[str, float]:
    cls_list = _split_equipment_classes(class_name)
    lvl = max(1, int(level or 1))
    lvl_scale = 1.0 + (min(lvl, 100) / 100.0) * 0.25
    blended_list = [_single_class_stat_weights(c, lvl_scale) for c in cls_list]
    weights: dict[str, float] = {}
    for k in blended_list[0]:
        weights[k] = round(sum(w[k] for w in blended_list) / float(len(blended_list)), 4)

    if overrides:
        for k, v in overrides.items():
            if k in weights:
                try:
                    weights[k] = float(v)
                except (TypeError, ValueError):
                    pass
    return weights


def normalize_wear_slot(wear_location: Optional[str], item_type: Optional[str] = None) -> Optional[str]:
    if wear_location:
        low_full = wear_location.strip().lower()
        if "dual wield" in low_full or "dual_wield" in low_full:
            return "dual_wield"
        tokens = [t.strip(".,;:") for t in low_full.split() if t.strip(".,;:")]
        for tok in tokens:
            if tok == "take":
                continue
            if tok in EQUIP_SLOT_CANON:
                return EQUIP_SLOT_CANON[tok]
    if item_type:
        it = item_type.strip().lower()
        if it == "weapon":
            return "wield"
        if it == "light":
            return "light"
    return None


class EquipmentManager:
    """Fact-based equipment scorer, restrictor, auto-equipper, and inventory planner."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        survival: Optional[SurvivalPlanner] = None,
        catalogue: Optional[CatalogueManager] = None,
        identify_mana_reserve: int = 20,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        eff_survival = (
            survival
            if survival is not None
            else SurvivalPlanner(db=db, gate=gate, clock=clock, wall_clock=wall_clock)
        )
        self.survival = eff_survival
        self.catalogue = catalogue or CatalogueManager(
            db=db, gate=gate, survival=eff_survival
        )
        self.identify_mana_reserve = identify_mana_reserve
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self._last_smithy_request_ts: Optional[float] = None
        self._carry_noop_backoff_until: float = 0.0

    def get_repository_item_sources(
        self,
        item_name: str,
        *,
        seller_category: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Query pre-populated historical item sources retaining distinct seller_category and equip_eligible=False."""
        try:
            from dod_bot_pkg.knowledge_access import KnowledgeRepository

            return KnowledgeRepository(self.db).get_item_sources(
                item_name, seller_category=seller_category, limit=limit
            )
        except Exception:
            return []

    def get_recommended_gear_targets(
        self,
        level: int,
        classes: list[str] | str,
        equipped_items: Optional[set[str] | list[str]] = None,
        *,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Return target equipment upgrades with stats, wear slots, and mob/shop acquisition sources."""
        if self.world_intel is None:
            return []
        rec = self.world_intel.recommend_for_character(
            level=level, classes=classes, equipped_items=equipped_items or (), limit=limit
        )
        targets = list(rec.get("equipment") or [])
        for entry in targets:
            nm = str(entry.get("item_name") or entry.get("name") or "").strip()
            if nm:
                entry.setdefault("repository_sources", self.get_repository_item_sources(nm, limit=5))
        return targets

    def is_carry_backoff_active(self) -> bool:
        return self._clock() < self._carry_noop_backoff_until

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        surv_utc = getattr(self.survival, "_now_utc", None)
        if callable(surv_utc):
            return float(surv_utc())
        if self._monotonic_clock is not None and self._monotonic_clock is not time.monotonic:
            val = float(self._clock())
            return val if val >= 1_000_000_000.0 else (1_700_000_000.0 + val)
        return float(time.time())

    def _char_level_for_path(self, player_state: Optional[dict[str, Any]] = None) -> Optional[int]:
        st = player_state or self.db.get_character_state()
        raw_lvl = st.get("level")
        return int(raw_lvl) if raw_lvl is not None else None

    def is_identify_capable(self) -> bool:
        return self.catalogue.is_identify_capable()

    def get_effective_stat_weights(
        self, class_name: Optional[str] = None, level: Optional[int] = None
    ) -> dict[str, float]:
        st = self.db.get_character_state()
        cls = class_name or st.get("class_name")
        lvl = level if level is not None else st.get("level")
        merged = self.db.get_merged_adaptive_params(class_name=cls)
        overrides = merged.get("gear_weights") or None
        if overrides is None and self.knowledge is not None:
            cls_low = str(cls or "global").strip().lower()
            try:
                claims = self.knowledge.query_claims(
                    domain="gear_weights",
                    verification_status="corroborated",
                    limit=10,
                )
            except Exception:
                claims = []
            for cl in claims:
                eff = cl.get("effects") or {}
                if not eff.get("replicated"):
                    continue
                scope_low = str(eff.get("scope") or "").strip().lower()
                if scope_low not in ("global", cls_low, f"class:{cls_low}"):
                    continue
                cand_w = eff.get("new_value")
                if isinstance(cand_w, dict) and cand_w:
                    overrides = cand_w
                    break
        if overrides is None and self.world_intel is not None and hasattr(self.world_intel, "get_verified_discovery_fact"):
            cls_low = str(cls or "global").strip().lower()
            for sc_cand in (cls_low, f"class:{cls_low}", "global"):
                try:
                    vf = self.world_intel.get_verified_discovery_fact("strategy", sc_cand, "gear_weights")
                    if (
                        vf
                        and vf.get("status") in ("validated", "context-dependent")
                        and vf.get("provenance") != "player_supplied"
                    ):
                        cand_w = json.loads(vf.get("fact_value_json") or "null")
                        if isinstance(cand_w, dict) and cand_w:
                            overrides = cand_w
                            break
                except Exception:
                    pass
        return get_class_stat_weights(cls, lvl, overrides=overrides)

    def has_sufficient_item_data(self, min_rows: int = 10) -> bool:
        return (self.db.get_item_stats_count() >= int(min_rows)) or self.is_identify_capable()

    def _record_data_gate_skip(
        self, gate_name: str, reason: str = "skipped: no item data"
    ) -> None:
        skips = self.db.get_kv("data_gate_skips", {})
        if not isinstance(skips, dict):
            skips = {}
        if skips.get(gate_name) == reason:
            return
        logger.info("%s %s", gate_name, reason)
        skips[gate_name] = reason
        self.db.set_kv("data_gate_skips", skips)

    def can_charisma_swap(self) -> tuple[bool, str]:
        if not self.has_sufficient_item_data():
            self._record_data_gate_skip("charisma_swap")
            return False, "skipped: no item data"
        return True, "ok"

    # ------------------------------------------------------------------
    # 1. Restrictions & Item Scoring from `item_stats`
    # ------------------------------------------------------------------
    @staticmethod
    def derive_keyword_candidates(
        item_name: str, keywords: Optional[str] = None, max_candidates: int = 10
    ) -> list[str]:
        stop = {"a", "an", "the", "some", "pair", "of", "in", "on", "for"}
        candidates: list[str] = []
        seen: set[str] = set()

        def _add(tok: str) -> None:
            clean = tok.strip(".,!?:;'\"").lower()
            if clean and clean not in stop and clean not in seen:
                seen.add(clean)
                candidates.append(clean)

        if keywords and keywords.strip():
            kw_toks = [t for t in strip_ansi(keywords).split() if t.strip(".,!?:;'\"")]
            if kw_toks:
                _add(kw_toks[-1])
                for t in reversed(kw_toks[:-1]):
                    _add(t)

        raw_toks = [
            t.strip(".,!?:;'\"")
            for t in strip_ansi(item_name).lower().split()
            if t.strip(".,!?:;'\"") not in stop
        ]
        if raw_toks:
            _add(raw_toks[-1])
            for t in reversed(raw_toks[:-1]):
                _add(t)

        return candidates[:max(1, int(max_candidates))] if candidates else ["item"]

    @staticmethod
    def derive_item_keyword(item_name: str, keywords: Optional[str] = None) -> str:
        cands = EquipmentManager.derive_keyword_candidates(item_name, keywords=keywords, max_candidates=1)
        return cands[0] if cands else "item"

    def is_item_identified(self, item: dict[str, Any]) -> bool:
        stats = item.get("stats") or []
        if stats:
            return True
        if item.get("item_type") and (
            item.get("wear_location")
            or item.get("level") is not None
            or item.get("special_properties") is not None
        ):
            return True
        raw = (item.get("raw_identify_text") or "").lower()
        if raw.startswith("object '") and ("its weight is" in raw or "armor class is" in raw):
            return True
        return False

    def check_item_restrictions(
        self,
        item: dict[str, Any],
        *,
        class_name: Optional[str] = None,
        alignment: Optional[int] = None,
        level: Optional[int] = None,
    ) -> tuple[bool, Optional[str]]:
        if int(item.get("needs_review") or 0) == 1:
            return False, f"needs_review:{item.get('review_reason') or 'flagged'}"

        st = self.db.get_character_state()
        cls = (class_name or st.get("class_name") or "").strip().lower()
        race = (st.get("race") or "").strip().lower()
        align = alignment if alignment is not None else st.get("alignment")
        char_lvl = level if level is not None else st.get("level")
        item_key = item.get("item_key")

        item_lvl = item.get("level")
        if char_lvl is not None and item_lvl is not None and int(item_lvl) > int(char_lvl):
            return False, f"level_restricted:item_lvl({item_lvl})>char_lvl({char_lvl})"

        props = " ".join(
            [
                str(item.get("special_properties") or ""),
                str(item.get("raw_identify_text") or ""),
            ]
        ).lower()

        # Refuse cursed / nodrop / noremove items
        curse_m = re.search(r"\b(cursed|curse|nodrop|no[-_ ]drop|noremove|no[-_ ]remove)\b", props)
        if curse_m:
            reason = f"cursed_or_nodrop:{curse_m.group(1)}"
            if item_key:
                self.db.flag_item_needs_review(item_key, reason)
            return False, reason

        # Refuse locked / sealed / no-equip items
        lock_m = re.search(r"\b(locked|sealed|no[-_ ]equip)\b", props)
        if lock_m:
            reason = f"locked_item:{lock_m.group(1)}"
            if item_key:
                self.db.flag_item_needs_review(item_key, reason)
            return False, reason

        if cls and item.get("name") and self.db.is_item_restricted_for_class(str(item["name"]), cls):
            return False, f"cached_item_restriction:{cls}"
        if item.get("name") and self.is_item_unwearable(str(item["name"]), class_name=cls):
            return False, f"unwearable_blocked:{cls or 'char'}"

        # Check alignment flags from "Special properties" and help text rules
        if align is not None:
            a_val = int(align)
            is_anti_good = bool(re.search(r"\banti[-_ ]?good\b", props))
            is_anti_evil = bool(re.search(r"\banti[-_ ]?evil\b", props))
            is_anti_neutral = bool(re.search(r"\banti[-_ ]?neutral\b", props))
            is_good_only = bool(re.search(r"\bgood[-_ ]?only\b|\bonly\s+good\b", props))
            is_evil_only = bool(re.search(r"\bevil[-_ ]?only\b|\bonly\s+evil\b", props))
            is_neutral_only = bool(re.search(r"\bneutral[-_ ]?only\b|\bonly\s+neutral\b", props))

            if (is_anti_good or is_evil_only) and a_val >= 350:
                return False, f"alignment_restricted:anti-good(align={a_val})"
            if (is_anti_evil or is_good_only) and a_val <= -350:
                return False, f"alignment_restricted:anti-evil(align={a_val})"
            if is_anti_neutral and -350 < a_val < 350:
                return False, f"alignment_restricted:anti-neutral(align={a_val})"
            if is_good_only and a_val < 350:
                return False, f"alignment_restricted:good-only(align={a_val})"
            if is_evil_only and a_val > -350:
                return False, f"alignment_restricted:evil-only(align={a_val})"
            if is_neutral_only and not (-350 < a_val < 350):
                return False, f"alignment_restricted:neutral-only(align={a_val})"

            # Check alignment shifts from stats or text against alignment_rules
            align_shift = 0
            for raw_label, raw_val in (item.get("stats") or []):
                if "alignment" in str(raw_label).lower():
                    m_sh = re.search(r"[+-]?\d+", str(raw_val))
                    if m_sh:
                        align_shift += int(m_sh.group(0))
            for m_sh in re.finditer(r"(?:affects?|shifts?)\s+alignment\s+(?:by\s+)?([+-]?\d+)", props):
                align_shift += int(m_sh.group(1))
            if align_shift != 0:
                projected = a_val + align_shift
                for scope_type, scope_name in (("class", cls), ("race", race)):
                    if not scope_name:
                        continue
                    rule = self.db.conn.execute(
                        "SELECT min_align, max_align FROM alignment_rules WHERE scope_type = ? AND LOWER(scope_name) = LOWER(?)",
                        (scope_type, scope_name),
                    ).fetchone()
                    if rule:
                        lo, hi = rule["min_align"], rule["max_align"]
                        if (lo is not None and projected < int(lo)) or (hi is not None and projected > int(hi)):
                            reason = f"alignment_shift_out_of_range:{a_val}{align_shift:+d}={projected}"
                            if item_key:
                                self.db.flag_item_needs_review(item_key, reason)
                            return False, reason

        # Check class restrictions (`anti-<class>`, `<class>-only`, `only <class>`) across multi-class combos
        if cls:
            from dod_bot_pkg.db import split_class_names

            cls_parts = [c.lower() for c in split_class_names(cls)] or [cls]
            known_classes = {
                "mage", "cleric", "thief", "warrior", "vampire", "druid",
                "ranger", "augurer", "paladin", "nephandi", "demon", "barbarian",
                "necromancer", "psionicist", "knight", "assassin",
            }
            only_matches = re.findall(r"\b([a-z]+)[-_ ]only\b|\bonly\s+([a-z]+)\b", props)
            allowed_only = {m[0] or m[1] for m in only_matches if (m[0] or m[1])}
            class_only_set = allowed_only & known_classes
            if class_only_set and not (set(cls_parts) & class_only_set):
                return False, f"class_restricted:only_{sorted(class_only_set)}_not_{cls}"

            for one_cls in cls_parts:
                if re.search(rf"\banti[-_ ]?{re.escape(one_cls)}\b", props):
                    return False, f"class_restricted:anti-{one_cls}"
                cls_help = (self.db.get_help_topic_body(one_cls) or "").lower()
                if cls_help and "cannot wear" in cls_help:
                    item_type = (item.get("item_type") or "").lower()
                    if item_type and f"cannot wear {item_type}" in cls_help:
                        return False, f"help_class_restricted:{one_cls}_cannot_wear_{item_type}"

        # Check minimum attribute stat prerequisites (e.g. `Requires str >= 14`, `Min Str: 14`, `Minimum Dexterity 15`)
        stat_field_map: list[tuple[tuple[str, str], tuple[str, ...]]] = [
            (("strength", "stat_str"), ("str", "strength")),
            (("intelligence", "stat_int"), ("int", "intelligence")),
            (("wisdom", "stat_wis"), ("wis", "wisdom")),
            (("dexterity", "stat_dex"), ("dex", "dexterity")),
            (("constitution", "stat_con"), ("con", "constitution")),
            (("charisma", "stat_cha"), ("cha", "charisma")),
            (("luck", "stat_lck"), ("lck", "luck")),
        ]
        for cols, aliases in stat_field_map:
            char_stat_val = next((st.get(c) for c in cols if st.get(c) is not None), None)
            if char_stat_val is None:
                continue
            alias_pat = "|".join(re.escape(a) for a in aliases)
            stat_patterns = (
                rf"\b(?:requires|min(?:imum)?|needs)\s+(?:at\s+least\s+)?(?:{alias_pat})\s*(?:>=|:|\s)\s*(\d+)",
                rf"\b(?:requires|min(?:imum)?|needs)\s+(?:at\s+least\s+)?(\d+)\s+(?:{alias_pat})\b",
            )
            for spat in stat_patterns:
                for sm in re.finditer(spat, props):
                    req_v = int(sm.group(1))
                    if int(char_stat_val) < req_v:
                        return (
                            False,
                            f"stat_restricted:{aliases[0]}({char_stat_val})<{req_v}",
                        )

        return True, None

    def score_item(
        self,
        item_or_key: str | dict[str, Any],
        *,
        class_name: Optional[str] = None,
        alignment: Optional[int] = None,
        level: Optional[int] = None,
    ) -> ItemEvaluation:
        if isinstance(item_or_key, str):
            item = self.db.get_item_with_stats(item_or_key)
            if item is None:
                return ItemEvaluation(
                    item_key=item_or_key,
                    name=item_or_key,
                    slot=None,
                    identified=False,
                    usable=False,
                    score=0.0,
                    refusal_reason="unidentified_not_in_db",
                    explanation="Item has no identify data in database; flagged instead of guessing.",
                )
        else:
            item = item_or_key

        name = str(item.get("name") or "unknown item")
        item_key = item.get("item_key")
        slot = normalize_wear_slot(item.get("wear_location"), item.get("item_type"))

        if not self.is_item_identified(item):
            return ItemEvaluation(
                item_key=item_key,
                name=name,
                slot=slot,
                identified=False,
                usable=False,
                score=0.0,
                refusal_reason="unidentified",
                explanation=f"'{name}' is unidentified (no identify stats); flagged for identification rather than guessed.",
            )

        usable, refusal = self.check_item_restrictions(
            item, class_name=class_name, alignment=alignment, level=level
        )
        if not usable:
            return ItemEvaluation(
                item_key=item_key,
                name=name,
                slot=slot,
                identified=True,
                usable=False,
                score=0.0,
                refusal_reason=refusal,
                explanation=f"Refused '{name}': {refusal}",
            )

        st = self.db.get_character_state()
        cls = class_name or st.get("class_name")
        lvl = level if level is not None else st.get("level")
        weights = self.get_effective_stat_weights(cls, lvl)

        breakdown: dict[str, float] = {}
        stats = item.get("stats") or []

        for raw_label, raw_val in stats:
            label = str(raw_label).strip().lower()
            val_str = str(raw_val).strip()

            m_num = re.search(r"-?\d+", val_str)
            if label in ("armor class", "ac") and m_num:
                ac_pts = float(int(m_num.group(0))) * weights["ac"]
                breakdown["ac"] = breakdown.get("ac", 0.0) + ac_pts
                continue

            if "armor class" in label and m_num:
                # In SMAUG, `Affects armor class by -15` improves AC by +15
                ac_pts = float(-int(m_num.group(0))) * weights["ac"]
                breakdown["ac"] = breakdown.get("ac", 0.0) + ac_pts
                continue

            if label == "damage average" and m_num:
                pts = float(int(m_num.group(0))) * weights["weapon_avg"]
                breakdown["weapon_damage"] = breakdown.get("weapon_damage", 0.0) + pts
                continue

            if label == "damage":
                m_rng = re.match(r"(\d+)\s*[-to]+\s*(\d+)", val_str)
                if m_rng and "weapon_damage" not in breakdown:
                    avg = (int(m_rng.group(1)) + int(m_rng.group(2))) / 2.0
                    breakdown["weapon_damage"] = avg * weights["weapon_avg"]
                continue

            if not m_num:
                continue
            val = int(m_num.group(0))

            if "hitroll" in label or "hit roll" in label or label == "hit":
                breakdown["hitroll"] = breakdown.get("hitroll", 0.0) + val * weights["hitroll"]
            elif "damroll" in label or "damage roll" in label or label == "dam":
                breakdown["damroll"] = breakdown.get("damroll", 0.0) + val * weights["damroll"]
            elif "hp" in label or "hit point" in label or "hitpoints" in label:
                breakdown["hp"] = breakdown.get("hp", 0.0) + val * weights["hp"]
            elif any(r in label for r in ("mana", "blood", "bp", "psi")):
                breakdown["resource"] = breakdown.get("resource", 0.0) + val * weights["resource"]
            elif label in ("mv", "move", "moves") or "movement" in label:
                breakdown["mv"] = breakdown.get("mv", 0.0) + val * float(weights.get("mv", 0.15))
            elif "strength" in label:
                breakdown["strength"] = breakdown.get("strength", 0.0) + val * weights["strength"]
            elif "dexterity" in label:
                breakdown["dexterity"] = breakdown.get("dexterity", 0.0) + val * weights["dexterity"]
            elif "constitution" in label:
                breakdown["constitution"] = breakdown.get("constitution", 0.0) + val * weights["constitution"]
            elif "intelligence" in label:
                breakdown["intelligence"] = breakdown.get("intelligence", 0.0) + val * weights["intelligence"]
            elif "wisdom" in label:
                breakdown["wisdom"] = breakdown.get("wisdom", 0.0) + val * weights["wisdom"]
            elif "charisma" in label:
                breakdown["charisma"] = breakdown.get("charisma", 0.0) + val * weights["charisma"]
            elif "luck" in label:
                breakdown["luck"] = breakdown.get("luck", 0.0) + val * weights["luck"]

        if slot in ("wield", "dual_wield") or str(item.get("item_type") or "").strip().lower() == "weapon":
            wsb = self.weapon_skill_bonus(
                item, class_name=cls, char_name=st.get("char_name")
            )
            if wsb["raw_score_bonus"] > 0:
                breakdown["weapon_skill_bonus"] = round(
                    wsb["raw_score_bonus"] * max(1.0, float(weights.get("weapon_avg", 1.0))),
                    3,
                )

        total = round(sum(breakdown.values()), 3)
        parts = [f"{k}={round(v, 2)}" for k, v in sorted(breakdown.items(), key=lambda kv: abs(kv[1]), reverse=True)]
        reason = f"'{name}' scored {total} for {cls or 'Default'} Lv{lvl or 1} ({', '.join(parts) if parts else 'base stats'})"

        return ItemEvaluation(
            item_key=item_key,
            name=name,
            slot=slot,
            identified=True,
            usable=True,
            score=total,
            breakdown=breakdown,
            explanation=reason,
        )

    @staticmethod
    def _normalize_item_tag(name: str) -> str:
        return re.sub(r"\s*\(\d+\)$", "", strip_ansi(str(name or "")).strip()).strip().lower()

    def _char_kv_bucket(self, kv_key: str, char_name: Optional[str] = None) -> dict[str, Any]:
        st = self.db.get_character_state()
        cname = str(char_name or st.get("char_name") or "default").strip().lower() or "default"
        raw = self.db.get_kv(kv_key, {})
        if not isinstance(raw, dict):
            return {}
        bucket = raw.get(cname)
        return dict(bucket) if isinstance(bucket, dict) else {}

    def _set_char_kv_bucket(self, kv_key: str, bucket: dict[str, Any], char_name: Optional[str] = None) -> None:
        st = self.db.get_character_state()
        cname = str(char_name or st.get("char_name") or "default").strip().lower() or "default"
        raw = self.db.get_kv(kv_key, {})
        root = dict(raw) if isinstance(raw, dict) else {}
        root[cname] = bucket
        self.db.set_kv(kv_key, root)

    def mark_item_unwearable(
        self,
        item_name: str,
        *,
        reason: str = "unwearable",
        class_name: Optional[str] = None,
        item_key: Optional[str] = None,
        raw_line: Optional[str] = None,
        char_name: Optional[str] = None,
    ) -> None:
        norm = self._normalize_item_tag(item_name)
        if not norm:
            return
        bucket = self._char_kv_bucket("unwearable_items", char_name=char_name)
        bucket[norm] = {"reason": reason, "ts": self._now_utc(), "item_key": item_key}
        self._set_char_kv_bucket("unwearable_items", bucket, char_name=char_name)
        cls = (class_name or self.db.get_character_state().get("class_name") or "").strip().lower()
        if cls:
            self.db.record_item_restriction(
                norm, cls, reason, item_key=item_key, raw_line=raw_line
            )

    def is_item_unwearable(
        self,
        item_name: str,
        *,
        class_name: Optional[str] = None,
        char_name: Optional[str] = None,
    ) -> bool:
        norm = self._normalize_item_tag(item_name)
        if not norm:
            return False
        bucket = self._char_kv_bucket("unwearable_items", char_name=char_name)
        if norm in bucket:
            return True
        cls = (class_name or self.db.get_character_state().get("class_name") or "").strip().lower()
        if cls and self.db.is_item_restricted_for_class(norm, cls):
            return True
        return False

    def mark_item_nodrop(
        self,
        item_name: str,
        *,
        reason: str = "nodrop",
        item_key: Optional[str] = None,
        char_name: Optional[str] = None,
    ) -> None:
        norm = self._normalize_item_tag(item_name)
        if not norm:
            return
        bucket = self._char_kv_bucket("nodrop_items", char_name=char_name)
        bucket[norm] = {"reason": reason, "ts": self._now_utc(), "item_key": item_key}
        self._set_char_kv_bucket("nodrop_items", bucket, char_name=char_name)
        if item_key:
            self.db.flag_item_needs_review(item_key, f"nodrop:{reason}")

    def is_item_nodrop(
        self,
        item_name: str,
        *,
        char_name: Optional[str] = None,
    ) -> bool:
        norm = self._normalize_item_tag(item_name)
        if not norm:
            return False
        bucket = self._char_kv_bucket("nodrop_items", char_name=char_name)
        return norm in bucket

    def extract_weapon_skill_type(self, item: dict[str, Any]) -> Optional[str]:
        """Extract SMAUG/DoD weapon skill category (`Weapon type:` / stats / weapon name)."""
        raw_id = strip_ansi(str(item.get("raw_identify_text") or ""))
        m_wt = re.search(r"\bWeapon\s+type\s*:\s*([A-Za-z][A-Za-z -]+)", raw_id, re.IGNORECASE)
        if m_wt:
            return m_wt.group(1).strip().lower()
        for raw_label, raw_val in item.get("stats") or []:
            lbl = str(raw_label).strip().lower()
            val = str(raw_val).strip().lower()
            if lbl in ("weapon_type", "weapon type", "weapon_skill", "weapon skill", "attack_type", "damage_type"):
                if val:
                    return val
        inferred = self._infer_weapon_type(item, raw_id)
        return inferred.lower() if inferred else None

    def weapon_skill_bonus(
        self,
        item: dict[str, Any],
        *,
        class_name: Optional[str] = None,
        char_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Compute SMAUG `weapon_prof_bonus_check`: bonus=(learned-50)//10; score=bonus/2 + bonus//4."""
        wtype = self.extract_weapon_skill_type(item)
        if not wtype:
            return {"skill_name": None, "learned_pct": 0, "bonus": 0, "raw_score_bonus": 0.0}

        st = self.db.get_character_state()
        cname = char_name or st.get("char_name")
        cls = class_name or st.get("class_name")
        rows = self.db.get_character_skills(char_name=cname, class_name=cls)

        wtype_low = wtype.strip().lower()
        wtype_root = wtype_low.split()[0].rstrip("s")
        candidate_aliases: set[str] = {wtype_low, wtype_low.rstrip("s"), wtype_root}
        for grp_name, members in _WEAPON_TYPE_SKILL_MAP.items():
            if wtype_low == grp_name or wtype_low in members or wtype_root in members:
                candidate_aliases.update(members)
                candidate_aliases.add(grp_name)

        matched_name: Optional[str] = None
        best_pct = 0
        for row in rows:
            sname = str(row.get("skill_name") or "").strip().lower()
            if not sname:
                continue
            s_root = sname.split()[0].rstrip("s")
            if (
                sname == wtype_low
                or sname.rstrip("s") == wtype_low.rstrip("s")
                or s_root == wtype_root
                or sname in candidate_aliases
                or s_root in candidate_aliases
            ):
                pct = int(row.get("current_pct") or 0)
                if pct >= best_pct:
                    best_pct = pct
                    matched_name = str(row.get("skill_name") or sname)

        if matched_name is None:
            for alias in sorted(candidate_aliases):
                pct = self.db.get_character_skill_pct(cname, cls, alias)
                if pct > best_pct:
                    best_pct = pct
                    matched_name = alias

        if best_pct <= 50:
            return {
                "skill_name": matched_name,
                "learned_pct": best_pct,
                "bonus": 0,
                "raw_score_bonus": 0.0,
            }
        b = (best_pct - 50) // 10
        raw_bonus = (b / 2.0) + (b // 4)
        return {
            "skill_name": matched_name,
            "learned_pct": best_pct,
            "bonus": b,
            "raw_score_bonus": float(raw_bonus),
        }

    def parse_worth_output(self, lines: list[str], *, persist_vitals: bool = True) -> dict[str, Optional[int]]:
        """Parse DoD/SMAUG `worth` output (`Hitroll`, `Damroll`, `Alignment`, `Armor`)."""
        joined = "\n".join(strip_ansi(l) for l in (lines or []))
        m_align = _WORTH_ALIGN_RE.search(joined)
        m_hit = _WORTH_HITROLL_RE.search(joined)
        m_dam = _WORTH_DAMROLL_RE.search(joined)
        m_ac = _WORTH_ARMOR_RE.search(joined)
        parsed: dict[str, Optional[int]] = {
            "alignment": int(m_align.group(1)) if m_align else None,
            "hitroll": int(m_hit.group(1)) if m_hit else None,
            "damroll": int(m_dam.group(1)) if m_dam else None,
            "ac": int(m_ac.group(1)) if m_ac else None,
        }
        if persist_vitals:
            upd = {k: v for k, v in parsed.items() if v is not None}
            if upd:
                self.db.update_character_vitals(**upd)
        return parsed

    async def check_worth_stats(
        self,
        *,
        respect_cooldown: bool = False,
        cooldown_key: str = "equipment:worth",
    ) -> dict[str, Optional[int]]:
        """Query `worth` via CommandGate and update character hitroll/damroll/alignment."""
        try:
            wres = await self.gate.send(
                "worth",
                cooldown_key=cooldown_key,
                respect_cooldown=respect_cooldown,
            )
        except FailedActionError:
            return {"alignment": None, "hitroll": None, "damroll": None, "ac": None}
        if wres.outcome != "ok" or not wres.lines:
            return {"alignment": None, "hitroll": None, "damroll": None, "ac": None}
        return self.parse_worth_output(wres.lines, persist_vitals=True)

    def compare_items(
        self,
        item_a: str | dict[str, Any],
        item_b: str | dict[str, Any],
        *,
        class_name: Optional[str] = None,
        alignment: Optional[int] = None,
        level: Optional[int] = None,
    ) -> dict[str, Any]:
        ev_a = self.score_item(item_a, class_name=class_name, alignment=alignment, level=level)
        ev_b = self.score_item(item_b, class_name=class_name, alignment=alignment, level=level)

        if not ev_a.usable and not ev_b.usable:
            return {"winner": None, "eval_a": ev_a, "eval_b": ev_b, "explanation": f"Neither usable: {ev_a.refusal_reason}; {ev_b.refusal_reason}"}
        if ev_a.usable and not ev_b.usable:
            return {"winner": ev_a, "eval_a": ev_a, "eval_b": ev_b, "explanation": f"{ev_a.name} wins because {ev_b.name} is unusable ({ev_b.refusal_reason})."}
        if ev_b.usable and not ev_a.usable:
            return {"winner": ev_b, "eval_a": ev_a, "eval_b": ev_b, "explanation": f"{ev_b.name} wins because {ev_a.name} is unusable ({ev_a.refusal_reason})."}

        winner = ev_a if ev_a.score >= ev_b.score else ev_b
        loser = ev_b if winner is ev_a else ev_a
        all_keys = sorted(set(winner.breakdown) | set(loser.breakdown))
        diffs = []
        for k in all_keys:
            d = round(winner.breakdown.get(k, 0.0) - loser.breakdown.get(k, 0.0), 2)
            if abs(d) > 0:
                diffs.append(f"{k}:{d:+g}")
        explanation = (
            f"Picked '{winner.name}' ({winner.score}) over '{loser.name}' ({loser.score})"
            + (f" due to {', '.join(diffs)}" if diffs else "")
        )
        return {"winner": winner, "eval_a": ev_a, "eval_b": ev_b, "explanation": explanation}

    # ------------------------------------------------------------------
    # 2. Identify New Items Respecting Resources (no guessing!)
    # ------------------------------------------------------------------
    async def identify_item(
        self, item_keyword: str, *, item_name_hint: Optional[str] = None
    ) -> dict[str, Any]:
        """Use `cast 'identify'` only when skill + resources allow; else examine/compare/value."""
        st = self.db.get_character_state()
        res_type = (st.get("resource_type") or "").lower()
        res_cur = st.get("resource_cur")

        # Additional mana/psi reserve check beyond CatalogueManager's bp buffer guard
        # (unless a verified identify book is available as a zero-mana fallback)
        has_id_book = bool(
            hasattr(self.catalogue, "_has_verified_identify_book_available")
            and self.catalogue._has_verified_identify_book_available()
        )
        force_fallback_reason: Optional[str] = None
        if res_type in ("m", "mana", "psi") and res_cur is not None and not has_id_book:
            if int(res_cur) < self.identify_mana_reserve:
                force_fallback_reason = f"low_resource:{res_cur}{res_type}<{self.identify_mana_reserve}"

        if force_fallback_reason is not None:
            # Execute non-spell inspect commands strictly via CommandGate
            kw = item_keyword.strip()
            hint = item_name_hint or kw
            fb_lines: list[str] = []
            for cmd in (f"examine {kw}", f"compare {kw}", f"value {kw}"):
                cd_key = f"equipment:fb:{cmd.lower()}"
                if self.gate.is_on_cooldown(cd_key):
                    continue
                try:
                    res = await self.gate.send(cmd, cooldown_key=cd_key)
                    if res.outcome == "ok" and res.lines:
                        fb_lines.extend(strip_ansi(l) for l in res.lines)
                except FailedActionError:
                    continue
            item_key = self.db.upsert_item(
                name=hint,
                keywords=kw,
                raw_identify_text="\n".join(fb_lines) if fb_lines else None,
            )
            self.db.enqueue_identify_item(item_key, hint, kw, source=force_fallback_reason)
            return {
                "method": "fallback_inspect",
                "reason": force_fallback_reason,
                "item_key": item_key,
                "identified": False,
                "flagged_unidentified": True,
            }

        kw_clean = str(item_keyword or "").strip()
        if kw_clean.lower() in {"", "here", "there", "ground", "floor", "wall", "none"}:
            flagged_set = [
                x for x in (self.db.get_kv("unidentified_items_flagged", []) or [])
                if str(x).strip().lower() != kw_clean.lower()
            ]
            self.db.set_kv("unidentified_items_flagged", flagged_set)
            return {
                "method": "skipped_invalid_keyword",
                "identified": False,
                "flagged_unidentified": False,
            }

        res = await self.catalogue.identify_or_inspect_item(
            item_keyword, item_name_hint=item_name_hint
        )
        item = self.db.get_item_with_stats(res["item_key"])
        identified = bool(item and self.is_item_identified(item))
        if identified:
            self.db.mark_identify_queue_done(res["item_key"], status="done")
            flagged_set = self.db.get_kv("unidentified_items_flagged", []) or []
            new_flagged = [
                x for x in flagged_set
                if str(x).strip().lower() not in {
                    kw_clean.lower(),
                    str(item_name_hint or "").strip().lower(),
                    str((item or {}).get("name") or "").strip().lower(),
                }
            ]
            if len(new_flagged) != len(flagged_set):
                self.db.set_kv("unidentified_items_flagged", new_flagged)
            deferred = dict(self.db.get_kv("unidentified_items_deferred", {}) or {})
            if deferred.pop(kw_clean.lower(), None) is not None:
                self.db.set_kv("unidentified_items_deferred", deferred)
        else:
            raw_fb = str((item or {}).get("raw_identify_text") or "").lower()
            missing_held = any(
                p in raw_fb
                for p in (
                    "you do not have that item",
                    "you don't see",
                    "see nothing like that",
                    "you are not carrying",
                )
            )
            if missing_held:
                flagged_set = [
                    x for x in (self.db.get_kv("unidentified_items_flagged", []) or [])
                    if str(x).strip().lower() != kw_clean.lower()
                ]
                self.db.set_kv("unidentified_items_flagged", flagged_set)
                self.db.mark_identify_queue_done(res["item_key"], status="not_held")
                return {
                    **res,
                    "identified": False,
                    "flagged_unidentified": False,
                }
            # Flag in DB & defer briefly so planner won't spin infinitely on unidentifiable targets
            flagged_set = self.db.get_kv("unidentified_items_flagged", [])
            if item_keyword not in flagged_set:
                flagged_set.append(item_keyword)
                self.db.set_kv("unidentified_items_flagged", flagged_set)
            deferred = dict(self.db.get_kv("unidentified_items_deferred", {}) or {})
            deferred[kw_clean.lower()] = float(self._clock()) + 60.0
            self.db.set_kv("unidentified_items_deferred", deferred)
            self.db.enqueue_identify_item(
                res["item_key"],
                item_name_hint or item_keyword,
                item_keyword,
                source=str(res.get("reason") or "unidentified"),
            )
        return {
            **res,
            "identified": identified,
            "flagged_unidentified": not identified,
        }

    async def drain_identify_queue(self, *, max_items: int = 10) -> dict[str, Any]:
        """Backfill identification for queued items once character becomes identify_capable."""
        if not self.is_identify_capable():
            return {"drained": 0, "attempted": 0, "skipped": "not_identify_capable"}
        pending = self.db.get_pending_identify_queue(limit=max_items)
        if not pending:
            return {"drained": 0, "attempted": 0, "identified_keys": []}
        identified_keys: list[str] = []
        for row in pending:
            item_key = row["item_key"]
            kw = (row.get("keyword") or self.derive_item_keyword(row["item_name"])).strip()
            res = await self.identify_item(kw, item_name_hint=row["item_name"])
            if res.get("identified"):
                self.db.mark_identify_queue_done(item_key, status="done")
                identified_keys.append(item_key)
                flagged_set = self.db.get_kv("unidentified_items_flagged", []) or []
                new_flagged = [x for x in flagged_set if str(x).lower() not in (kw.lower(), row["item_name"].lower())]
                if len(new_flagged) != len(flagged_set):
                    self.db.set_kv("unidentified_items_flagged", new_flagged)
            else:
                self.db.increment_identify_queue_attempt(item_key)
        return {
            "drained": len(identified_keys),
            "attempted": len(pending),
            "identified_keys": identified_keys,
        }

    # ------------------------------------------------------------------
    # 3. Auto-equip upgrades (wear, wield, hold) — keep old until confirmed!
    # ------------------------------------------------------------------
    def detect_durability_warning(self, line: str, *, context: str = "combat") -> Optional[dict[str, Any]]:
        """Flag `repair_needed = True` (and `repair_severe` if severe) on equipment or combat gear wear."""
        hit = is_gear_durability_warning(line, context=context)
        if not hit:
            return None
        severe = bool(REPAIR_SEVERE_RE.search(str(hit)) or REPAIR_SEVERE_RE.search(strip_ansi(line)))
        self.db.set_kv("repair_needed", True)
        if severe:
            self.db.set_kv("repair_severe", True)
        self.db.set_kv("last_durability_warning", strip_ansi(line).strip())
        return {"repair_needed": True, "severe": severe, "warning": hit, "line": strip_ansi(line).strip()}

    def parse_equipment_output(self, lines: list[str]) -> dict[str, str]:
        worn: dict[str, str] = {}
        slot_counts: dict[str, int] = {}
        damaged_items: list[dict[str, Any]] = []
        worn_copy_counts: dict[str, int] = {}
        st = self.db.get_character_state()
        for raw in lines:
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            low = clean.lower()
            if low.startswith("you are using") or low == "nothing.":
                continue
            dur_hit = self.detect_durability_warning(clean, context="equipment")
            m = EQUIP_SLOT_LINE_RE.match(clean)
            if m:
                raw_slot = m.group(1).strip().lower()
                raw_rest = m.group(2).strip()
                item_name = _EQUIP_CONDITION_PREFIX_RE.sub("", raw_rest).strip()
                # Also strip any leftover bracketed pct tag e.g. [25%]
                clean_item_name = _EQUIP_PCT_CONDITION_RE.sub("", item_name).strip() or item_name
                base_slot = "unknown"
                for k, canon in sorted(
                    EQUIP_SLOT_CANON.items(), key=lambda kv: len(kv[0]), reverse=True
                ):
                    if k in raw_slot:
                        base_slot = canon
                        break
                if base_slot != "unknown" and clean_item_name:
                    slot_counts[base_slot] = slot_counts.get(base_slot, 0) + 1
                    slot = base_slot
                    if base_slot in PAIRED_EQUIP_SLOTS and slot_counts[base_slot] >= 2:
                        slot = f"{base_slot}_2"
                    worn[slot] = clean_item_name
                    kw_derived = self.derive_item_keyword(clean_item_name)
                    if clean_item_name.rstrip(".").lower() != "something":
                        worn_copy_counts[clean_item_name.lower()] = worn_copy_counts.get(clean_item_name.lower(), 0) + 1
                    if dur_hit is not None:
                        damaged_items.append(
                            {
                                "slot": slot,
                                "base_slot": base_slot,
                                "raw_slot": raw_slot,
                                "condition": str(dur_hit.get("warning") or ""),
                                "severe": bool(dur_hit.get("severe")),
                                "item_name": clean_item_name,
                                "keyword": kw_derived,
                            }
                        )
                    existing = self.db.get_equipped_gear(slot)
                    if not existing or not str(existing[0].get("item_name") or "").strip():
                        self.db.upsert_equipped_gear(
                            slot=slot,
                            item_key=None,
                            item_name=clean_item_name,
                            keyword=kw_derived,
                            score=0.0,
                        )
                    continue
            self.db.log_unknown_line(
                raw_ansi=raw,
                plain_text=clean,
                context_mode="equipment_worn",
                room_vnum=st.get("room_vnum"),
                in_combat=bool(st.get("in_combat")),
            )
        if worn:
            self.db.set_kv("worn_item_copies", worn_copy_counts)
            self.db.set_kv("damaged_worn_items", damaged_items)
            self.db.set_kv("repair_severe", any(bool(d.get("severe")) for d in damaged_items))
        return worn

    async def repair_damaged_gear(
        self,
        *,
        room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """DoD blacksmith protocol: remove all copies of each damaged item, `repair <kw>` / `repair 2.<kw>`, then re-wear."""
        damaged_raw = list(self.db.get_kv("damaged_worn_items", []) or [])
        copy_counts = dict(self.db.get_kv("worn_item_copies", {}) or {})
        targets: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for entry in damaged_raw:
            if not isinstance(entry, dict):
                continue
            base_slot = str(entry.get("base_slot") or entry.get("slot") or "").lower()
            if base_slot in ("light", "hold"):
                continue
            iname = str(entry.get("item_name") or "").strip()
            kw = str(entry.get("keyword") or self.derive_item_keyword(iname)).strip()
            if not iname or not kw or iname.lower() in seen_names:
                continue
            seen_names.add(iname.lower())
            copies = max(1, int(copy_counts.get(iname.lower()) or 1))
            targets.append(
                {
                    "slot": base_slot,
                    "item_name": iname,
                    "keyword": kw,
                    "copies": copies,
                    "condition": entry.get("condition") or "",
                }
            )

        if not targets:
            return {"ok": True, "mended": 0, "skipped": "no_repairable_worn_items"}

        mended = 0
        cant_afford = False
        commands_sent: list[str] = []
        still_damaged: list[dict[str, Any]] = []

        for tgt in targets:
            kw = tgt["keyword"]
            slot = tgt["slot"]
            copies = int(tgt["copies"])
            offs = 0
            for idx in range(copies):
                rcmd = f"remove {kw}"
                commands_sent.append(rcmd)
                try:
                    rres = await self.gate.send(
                        rcmd,
                        cooldown_key=f"equip:repair_remove:{kw}:{idx + 1}",
                        respect_cooldown=False,
                    )
                except FailedActionError:
                    break
                r_low = "\n".join(strip_ansi(l) for l in (rres.lines or [])).lower()
                if any(tok in r_low for tok in ("stop using", "you remove", "you stop wearing")):
                    offs += 1
                else:
                    break

            if offs <= 0:
                still_damaged.append(tgt)
                continue

            item_mended = 0
            try:
                for i in range(offs):
                    rep_cmd = f"repair {i + 1}.{kw}" if i > 0 else f"repair {kw}"
                    commands_sent.append(rep_cmd)
                    try:
                        rep_res = await self.gate.send(
                            rep_cmd,
                            cooldown_key=f"equip:repair:{room_key or 'smith'}:{kw}:{i + 1}",
                            respect_cooldown=False,
                        )
                    except FailedActionError:
                        continue
                    rep_low = "\n".join(strip_ansi(l) for l in (rep_res.lines or [])).lower()
                    if any(tok in rep_low for tok in ("cannot afford", "can't afford", "not enough", "don't have enough")):
                        cant_afford = True
                        break
                    if rep_res.outcome == "ok" and REPAIR_CONFIRM_RE.search(rep_low):
                        item_mended += 1
                        mended += 1
            finally:
                wear_verb = "wield" if slot == "wield" else ("dual" if slot == "dual_wield" else "wear")
                for widx in range(offs):
                    wcmd = f"{wear_verb} {kw}"
                    commands_sent.append(wcmd)
                    try:
                        await self.gate.send(
                            wcmd,
                            cooldown_key=f"equip:repair_wear:{kw}:{widx + 1}",
                            respect_cooldown=False,
                        )
                    except FailedActionError:
                        pass

            # Keep partially repaired multi-copy targets queued until every removed copy is confirmed.
            if cant_afford or item_mended < offs:
                still_damaged.append(tgt)

        if not still_damaged and not cant_afford:
            self.db.set_kv("damaged_worn_items", [])
            self.db.set_kv("repair_needed", False)
            self.db.set_kv("repair_severe", False)
        return {
            "ok": (not cant_afford and len(still_damaged) == 0),
            "mended": mended,
            "still_damaged": still_damaged,
            "cant_afford": cant_afford,
            "commands_sent": commands_sent,
        }

    @staticmethod
    def _equip_command_for_slot(slot: str, keyword: str) -> str:
        if slot == "wield":
            return f"wield {keyword}"
        if slot == "dual_wield":
            return f"dual {keyword}"
        if slot in ("hold", "light"):
            return f"hold {keyword}"
        return f"wear {keyword}"

    @staticmethod
    def is_two_handed_weapon(item: Optional[dict[str, Any]]) -> bool:
        if not item:
            return False
        parts = [
            str(item.get("wear_location") or ""),
            str(item.get("special_properties") or ""),
            str(item.get("raw_identify_text") or ""),
        ]
        for lbl, val in item.get("stats") or []:
            parts.append(f"{lbl} {val}")
        blob = " ".join(parts)
        return bool(_TWO_HANDED_RE.search(blob))

    def _is_equipped_slot_two_handed(self, gear_row: Optional[dict[str, Any]]) -> bool:
        if not gear_row:
            return False
        ikey = gear_row.get("item_key")
        if ikey:
            full = self.db.get_item_with_stats(str(ikey))
            if full and self.is_two_handed_weapon(full):
                return True
        return bool(_TWO_HANDED_RE.search(str(gear_row.get("item_name") or "")))

    def _has_dual_wield_unlocked(
        self,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
    ) -> bool:
        st = self.db.get_character_state()
        cls = class_name if class_name is not None else st.get("class_name")
        lvl = level if level is not None else st.get("level")
        return bool(
            self.db.character_has_usable_skill(
                cls, "dual wield", lvl, char_name=st.get("char_name")
            )
            or self.db.character_has_usable_skill(
                cls, "dual_wield", lvl, char_name=st.get("char_name")
            )
        )

    async def _verify_dual_wield_help(self) -> bool:
        for topic in ("dual wield", "dual"):
            cached = self.db.get_help_topic_body(topic)
            if not cached:
                cap = self.db.get_command_capture(f"help {topic}")
                if cap:
                    cached = cap.get("plain_text")
            if cached and cached.strip() and "no help on that word" not in cached.lower():
                return True
        if self.db.get_command_registry_entry("dual") is not None:
            return True
        for topic in ("dual wield", "dual"):
            cd_key = f"equipment:help:{topic.replace(' ', '_')}"
            if self.gate.is_on_cooldown(cd_key):
                continue
            cmd = f"help '{topic}'" if " " in topic else f"help {topic}"
            try:
                hres = await self.gate.send(cmd, cooldown_key=cd_key)
            except FailedActionError:
                continue
            if hres.outcome == "ok" and hres.lines:
                raw = "\n".join(hres.lines)
                plain = "\n".join(strip_ansi(l) for l in hres.lines)
                if plain.strip() and "no help on that word" not in plain.lower():
                    self.db.save_command_capture(f"help {topic}", raw, plain)
                    self.db.upsert_help_topic(
                        primary_keyword=topic.upper(),
                        min_level=0,
                        aliases=[topic.upper()],
                        keywords_raw=topic.upper(),
                        body_raw_ansi=raw,
                        body_plain=plain,
                    )
                    return True
        return False

    def _delete_equipped_gear_slot(self, slot: str) -> None:
        if hasattr(self.db, "remove_equipped_gear"):
            self.db.remove_equipped_gear(slot)
        else:
            self.db.conn.execute(
                "DELETE FROM equipped_gear WHERE LOWER(slot) = LOWER(?)",
                (slot.strip(),),
            )
            self.db.conn.commit()

    async def equip_if_upgrade(
        self,
        item_keyword: str,
        item_or_key: str | dict[str, Any],
        *,
        target_slot: Optional[str] = None,
        verify_score: bool = False,
        verify_worth: bool = False,
    ) -> dict[str, Any]:
        ev = self.score_item(item_or_key)
        if not ev.identified:
            flagged = self.db.get_kv("unidentified_items_flagged", [])
            if ev.name not in flagged:
                flagged.append(ev.name)
                self.db.set_kv("unidentified_items_flagged", flagged)
            return {"equipped": False, "reason": "unidentified_flagged", "evaluation": ev}

        if not ev.usable:
            return {"equipped": False, "reason": ev.refusal_reason, "evaluation": ev}

        if not ev.slot and not target_slot:
            return {"equipped": False, "reason": "not_wearable", "evaluation": ev}

        item_dict: Optional[dict[str, Any]] = (
            self.db.get_item_with_stats(item_or_key)
            if isinstance(item_or_key, str)
            else item_or_key
        )
        is_2h = self.is_two_handed_weapon(item_dict)

        raw_slot = (target_slot or ev.slot or "").lower()
        base_slot = raw_slot[:-2] if raw_slot.endswith("_2") else raw_slot
        equipped_by_slot = {
            g["slot"].lower(): g for g in self.db.get_equipped_gear()
        }

        cur_gear: Optional[dict[str, Any]] = None
        chosen_slot: str = raw_slot or (ev.slot or "").lower()
        conflict_slots: list[str] = []
        conflict_reason: Optional[str] = None

        if base_slot in PAIRED_EQUIP_SLOTS:
            slot1 = base_slot
            slot2 = f"{base_slot}_2"
            if raw_slot == slot2:
                chosen_slot = slot2
                cur_gear = equipped_by_slot.get(slot2)
            elif raw_slot == slot1 and target_slot == slot1:
                chosen_slot = slot1
                cur_gear = equipped_by_slot.get(slot1)
            else:
                g1 = equipped_by_slot.get(slot1)
                g2 = equipped_by_slot.get(slot2)
                if g1 is None:
                    chosen_slot = slot1
                    cur_gear = None
                elif g2 is None:
                    chosen_slot = slot2
                    cur_gear = None
                else:
                    if float(g1["score"]) <= float(g2["score"]):
                        chosen_slot = slot1
                        cur_gear = g1
                    else:
                        chosen_slot = slot2
                        cur_gear = g2
        else:
            cur_wield = equipped_by_slot.get("wield")
            cur_dual = equipped_by_slot.get("dual_wield")
            cur_shield = equipped_by_slot.get("shield")
            cur_hold = equipped_by_slot.get("hold")

            if target_slot is None and chosen_slot == "wield" and not is_2h:
                if (
                    cur_wield is not None
                    and self._has_dual_wield_unlocked()
                    and not self._is_equipped_slot_two_handed(cur_wield)
                ):
                    wield_gain = ev.score - float(cur_wield["score"])
                    dual_blocked_score = (
                        (float(cur_dual["score"]) if cur_dual else 0.0)
                        + (float(cur_shield["score"]) if cur_shield else 0.0)
                        + (float(cur_hold["score"]) if cur_hold else 0.0)
                    )
                    dual_gain = ev.score - dual_blocked_score
                    if dual_gain > 0 and (dual_gain >= wield_gain or ev.score <= float(cur_wield["score"])):
                        chosen_slot = "dual_wield"
                    elif wield_gain <= 0 and dual_gain <= 0 and (cur_shield or cur_hold):
                        chosen_slot = "dual_wield"

            if chosen_slot == "dual_wield":
                if is_2h:
                    return {
                        "equipped": False,
                        "reason": "cannot_dual_wield_two_handed",
                        "target_slot": "dual_wield",
                        "evaluation": ev,
                    }
                if not self._has_dual_wield_unlocked():
                    return {
                        "equipped": False,
                        "reason": "dual_wield_not_unlocked",
                        "target_slot": "dual_wield",
                        "evaluation": ev,
                    }
                if cur_wield is None:
                    # First weapon must occupy primary wield slot
                    chosen_slot = "wield"
                    cur_gear = None
                elif self._is_equipped_slot_two_handed(cur_wield):
                    # Cannot dual wield with a 2H weapon in primary hand; compare against replacing 2H
                    chosen_slot = "wield"
                    cur_gear = cur_wield
                else:
                    if not await self._verify_dual_wield_help():
                        return {
                            "equipped": False,
                            "reason": "dual_wield_help_unverified",
                            "target_slot": "dual_wield",
                            "evaluation": ev,
                        }
                    cur_gear = cur_dual
                    if cur_shield is not None:
                        conflict_slots.append("shield")
                    if cur_hold is not None:
                        conflict_slots.append("hold")
                    if conflict_slots:
                        conflict_reason = "dual_wield_conflict_with_shield_or_hold"

            elif chosen_slot == "wield" and is_2h:
                cur_gear = cur_wield
                for c_slot in ("dual_wield", "shield", "hold"):
                    if c_slot in equipped_by_slot:
                        conflict_slots.append(c_slot)
                if conflict_slots:
                    conflict_reason = "two_handed_weapon_conflict"

            elif chosen_slot in ("shield", "hold"):
                cur_gear = equipped_by_slot.get(chosen_slot)
                if cur_dual is not None:
                    conflict_slots.append("dual_wield")
                    conflict_reason = f"{chosen_slot}_conflict_with_dual_wield"
                if cur_wield is not None and self._is_equipped_slot_two_handed(cur_wield):
                    conflict_slots.append("wield")
                    conflict_reason = f"{chosen_slot}_conflict_with_two_handed"
            else:
                cur_gear = equipped_by_slot.get(chosen_slot)

        if chosen_slot == "light" and cur_gear is not None:
            cur_l_name = str(cur_gear.get("item_name") or "").strip()
            if cur_l_name and is_permanent_light_name(cur_l_name) and is_burnable_light_name(ev.name):
                return {
                    "equipped": False,
                    "reason": "permanent_light_protected",
                    "target_slot": chosen_slot,
                    "protected_item": cur_l_name,
                    "evaluation": ev,
                }

        slots_to_remove: list[tuple[str, dict[str, Any]]] = []
        if cur_gear is not None:
            slots_to_remove.append((chosen_slot, cur_gear))
        for c_slot in conflict_slots:
            if c_slot != chosen_slot and c_slot in equipped_by_slot:
                slots_to_remove.append((c_slot, equipped_by_slot[c_slot]))

        existing_total = sum(float(g["score"]) for _, g in slots_to_remove)
        if slots_to_remove and ev.score <= existing_total:
            return {
                "equipped": False,
                "reason": conflict_reason or "not_an_upgrade",
                "target_slot": chosen_slot,
                "current_score": existing_total,
                "candidate_score": ev.score,
                "evaluation": ev,
            }

        is_weapon = (
            chosen_slot in ("wield", "dual_wield")
            or bool(item_dict and str(item_dict.get("item_type") or "").strip().lower() == "weapon")
        )
        if is_weapon and equipped_by_slot.get("wield") is not None and item_dict is not None:
            hd_sum = self._weapon_hit_dam_sum(item_dict)
            if hd_sum is not None and hd_sum < 0:
                return {
                    "equipped": False,
                    "reason": "negative_hitroll_damroll_weapon",
                    "target_slot": chosen_slot,
                    "evaluation": ev,
                }

        old_key_for_loop = (
            cur_gear.get("item_key") or cur_gear.get("item_name")
            if cur_gear
            else None
        )
        new_key_for_loop = ev.item_key or ev.name
        if self.db.is_gear_swap_blocked_by_loop(chosen_slot, old_key_for_loop, new_key_for_loop):
            self.db.upsert_process_lesson(
                domain="equipment",
                scope=f"slot:{chosen_slot}",
                lesson_key=f"swap_loop:{chosen_slot}:{old_key_for_loop or 'empty'}:{new_key_for_loop}",
                trigger_condition="gear_swap_oscillation_or_prior_rollback",
                action={"type": "block_gear_swap", "slot": chosen_slot, "old_key": old_key_for_loop, "new_key": new_key_for_loop},
                regressions_delta=1,
            )
            return {
                "equipped": False,
                "reason": "swap_loop_blocked",
                "target_slot": chosen_slot,
                "evaluation": ev,
            }

        need_stat_verify = bool(verify_score or verify_worth)
        pre_state_for_score = self.db.get_character_state() if need_stat_verify else {}
        hitroll_before = pre_state_for_score.get("hitroll")
        damroll_before = pre_state_for_score.get("damroll")
        if verify_worth and hitroll_before is None and slots_to_remove:
            worth_pre = await self.check_worth_stats(
                respect_cooldown=False,
                cooldown_key=f"equipment:worth_pre:{chosen_slot}",
            )
            if worth_pre.get("hitroll") is not None:
                hitroll_before = worth_pre["hitroll"]
            if damroll_before is None and worth_pre.get("damroll") is not None:
                damroll_before = worth_pre["damroll"]

        equip_cmd = self._equip_command_for_slot(chosen_slot, item_keyword)
        removed_items: list[tuple[str, dict[str, Any]]] = []
        for rem_slot, rem_gear in slots_to_remove:
            try:
                rres = await self.gate.send(
                    f"remove {rem_gear['keyword']}",
                    cooldown_key=f"equipment:remove:{rem_slot}:{rem_gear['keyword']}",
                )
                rem_txt = "\n".join(strip_ansi(l) for l in (rres.lines or [])).lower()
                if rres.outcome != "ok" and "not using that item" not in rem_txt:
                    for prev_slot, prev_gear in reversed(removed_items):
                        try:
                            await self.gate.send(
                                self._equip_command_for_slot(prev_slot, prev_gear["keyword"]),
                                cooldown_key=f"equipment:restore:{prev_slot}",
                            )
                        except FailedActionError:
                            pass
                    return {"equipped": False, "reason": "remove_old_failed", "evaluation": ev}
                removed_items.append((rem_slot, rem_gear))
            except FailedActionError as exc:
                if "not using that item" in str(exc).lower():
                    continue
                for prev_slot, prev_gear in reversed(removed_items):
                    try:
                        await self.gate.send(
                            self._equip_command_for_slot(prev_slot, prev_gear["keyword"]),
                            cooldown_key=f"equipment:restore:{prev_slot}",
                        )
                    except FailedActionError:
                        pass
                return {"equipped": False, "reason": str(exc), "evaluation": ev}

        # Attempt equipping new item; detect zaps/restrictions or too-heavy, restore old pieces on any failure!
        confirmed_worn = False
        restriction_reason: Optional[str] = None
        too_heavy = False
        raw_lines_text = ""
        try:
            eres = await self.gate.send(
                equip_cmd,
                cooldown_key=f"equipment:wear:{chosen_slot}:{item_keyword}",
            )
            raw_lines_text = "\n".join(strip_ansi(l) for l in eres.lines)
            if _TOO_HEAVY_RE.search(raw_lines_text):
                too_heavy = True
            elif _PERMANENT_UNWEARABLE_RE.search(raw_lines_text):
                restriction_reason = self._extract_wear_restriction_reason(eres.lines) or f"unwearable:{raw_lines_text[:120]}"
            joined = raw_lines_text.lower()
            if (
                not too_heavy
                and restriction_reason is None
                and eres.outcome == "ok"
            ):
                if any(h in joined for h in EQUIP_SUCCESS_HINTS):
                    confirmed_worn = True
                elif not joined.strip():
                    # Silent/empty wear reply: verify actual equipment readback before trusting equip state
                    try:
                        qres = await self.gate.send(
                            "equipment",
                            cooldown_key=f"equipment:verify_wear:{chosen_slot}",
                            respect_cooldown=False,
                        )
                        q_low = "\n".join(strip_ansi(l) for l in (qres.lines or [])).lower()
                        ev_low = str(ev.name or "").strip().lower()
                        kw_low = item_keyword.strip().lower()
                        if qres.outcome == "ok" and q_low and (
                            (ev_low and ev_low in q_low) or (kw_low and kw_low in q_low)
                        ):
                            confirmed_worn = True
                    except FailedActionError:
                        confirmed_worn = False
        except FailedActionError as exc:
            raw_lines_text = str(exc)
            if _TOO_HEAVY_RE.search(raw_lines_text):
                too_heavy = True
            elif _PERMANENT_UNWEARABLE_RE.search(raw_lines_text):
                restriction_reason = self._extract_wear_restriction_reason([raw_lines_text]) or f"unwearable:{raw_lines_text[:120]}"
            confirmed_worn = False

        if not confirmed_worn:
            if restriction_reason and not too_heavy:
                cls = (self.db.get_character_state().get("class_name") or "unknown").strip().lower()
                self.mark_item_unwearable(
                    ev.name,
                    reason=restriction_reason,
                    class_name=cls,
                    item_key=ev.item_key,
                    raw_line=raw_lines_text,
                )
                if ev.item_key:
                    self.db.flag_item_needs_review(ev.item_key, restriction_reason)
            for prev_slot, prev_gear in reversed(removed_items):
                restore_cmd = self._equip_command_for_slot(prev_slot, prev_gear["keyword"])
                try:
                    await self.gate.send(restore_cmd, cooldown_key=f"equipment:restore:{prev_slot}")
                except FailedActionError:
                    pass
            return {
                "equipped": False,
                "reason": "too_heavy" if too_heavy else (restriction_reason or "new_item_not_confirmed_kept_old"),
                "too_heavy": too_heavy,
                "restricted": bool(restriction_reason and not too_heavy),
                "target_slot": chosen_slot,
                "evaluation": ev,
            }

        # Optional post-wear `score` / `worth` verification for hitroll rollback
        hitroll_delta = 0
        damroll_delta = 0
        if need_stat_verify and removed_items and not self.gate.is_on_cooldown(f"equipment:score_verify:{chosen_slot}"):
            if hitroll_before is not None:
                hit_after: Optional[int] = None
                dam_after: Optional[int] = None
                try:
                    if not verify_worth:
                        sres = await self.gate.send(
                            "score",
                            cooldown_key=f"equipment:score_verify:{chosen_slot}",
                            respect_cooldown=False,
                        )
                        if sres.outcome == "ok" and sres.lines:
                            s_joined = "\n".join(strip_ansi(l) for l in sres.lines)
                            m_hit = re.search(r"\bHit(?:roll)?\s*:\s*([+-]?\d+)", s_joined, re.IGNORECASE)
                            m_dam = re.search(r"\bDam(?:roll|age)?\s*:\s*([+-]?\d+)", s_joined, re.IGNORECASE)
                            hit_after = int(m_hit.group(1)) if m_hit else None
                            dam_after = int(m_dam.group(1)) if m_dam else None
                    if hit_after is None:
                        worth_after = await self.check_worth_stats(
                            respect_cooldown=False,
                            cooldown_key=f"equipment:worth_post:{chosen_slot}",
                        )
                        hit_after = worth_after.get("hitroll")
                        if dam_after is None:
                            dam_after = worth_after.get("damroll")
                    if hit_after is not None:
                        hitroll_delta = hit_after - int(hitroll_before)
                        if dam_after is not None and damroll_before is not None:
                            damroll_delta = dam_after - int(damroll_before)
                        self.db.update_character_vitals(
                            hitroll=hit_after,
                            **({"damroll": dam_after} if dam_after is not None else {}),
                        )
                        needs_rollback = (
                            hitroll_delta < 0
                            and (
                                chosen_slot in ("wield", "dual_wield")
                                or (hitroll_delta + damroll_delta) < 0
                                or abs(hitroll_delta) >= 2
                            )
                        )
                        if needs_rollback:
                            try:
                                await self.gate.send(
                                    f"remove {item_keyword}",
                                    cooldown_key=f"equipment:rollback_remove:{chosen_slot}:{item_keyword}",
                                    respect_cooldown=False,
                                )
                            except FailedActionError:
                                pass
                            for prev_slot, prev_gear in reversed(removed_items):
                                restore_cmd = self._equip_command_for_slot(prev_slot, prev_gear["keyword"])
                                try:
                                    await self.gate.send(
                                        restore_cmd,
                                        cooldown_key=f"equipment:rollback_restore:{prev_slot}",
                                        respect_cooldown=False,
                                    )
                                except FailedActionError:
                                    pass
                            self.db.record_gear_swap_history(
                                slot=chosen_slot,
                                old_item_key=old_key_for_loop,
                                new_item_key=new_key_for_loop,
                                old_item_name=cur_gear["item_name"] if cur_gear else None,
                                new_item_name=ev.name,
                                outcome="rolled_back",
                                reason=f"hitroll_dropped:{hitroll_before}->{hit_after}",
                                hitroll_delta=hitroll_delta,
                                damroll_delta=damroll_delta,
                            )
                            self.db.upsert_process_lesson(
                                domain="equipment",
                                scope=f"slot:{chosen_slot}",
                                lesson_key=f"hitroll_rollback:{chosen_slot}:{new_key_for_loop}",
                                trigger_condition="post_wear_score_hitroll_regression",
                                action={"type": "rollback_gear_swap", "slot": chosen_slot, "hitroll_delta": hitroll_delta},
                                regressions_delta=1,
                                evidence={"old_item": cur_gear["item_name"] if cur_gear else None, "new_item": ev.name, "hitroll_before": hitroll_before, "hitroll_after": hit_after},
                            )
                            if verify_worth and chosen_slot not in ("wield", "dual_wield"):
                                self.mark_item_unwearable(
                                    ev.name,
                                    reason=f"worth_hitroll_dropped:{hitroll_before}->{hit_after}",
                                    item_key=ev.item_key,
                                )
                            return {
                                "equipped": False,
                                "rolled_back": True,
                                "reason": f"hitroll_rollback:{hitroll_before}->{hit_after}",
                                "hitroll_delta": hitroll_delta,
                                "damroll_delta": damroll_delta,
                                "target_slot": chosen_slot,
                                "evaluation": ev,
                            }
                except FailedActionError:
                    pass

        removed_conflicts: list[str] = []
        for rem_slot, _ in removed_items:
            if rem_slot != chosen_slot:
                self._delete_equipped_gear_slot(rem_slot)
                removed_conflicts.append(rem_slot)

        self.db.upsert_equipped_gear(
            slot=chosen_slot,
            item_key=ev.item_key,
            item_name=ev.name,
            keyword=item_keyword,
            score=ev.score,
        )
        if removed_items or cur_gear is not None:
            self.db.record_gear_swap_history(
                slot=chosen_slot,
                old_item_key=old_key_for_loop,
                new_item_key=new_key_for_loop,
                old_item_name=cur_gear["item_name"] if cur_gear else None,
                new_item_name=ev.name,
                outcome="applied",
                reason="upgrade",
                hitroll_delta=hitroll_delta,
                damroll_delta=damroll_delta,
            )
        hub = getattr(self, "integration", None)
        if hub is not None and hasattr(hub, "emit"):
            try:
                hub.emit(
                    "equipment_changed",
                    {
                        "slot": chosen_slot,
                        "item_name": ev.name,
                        "item_key": ev.item_key,
                        "score": ev.score,
                        "replaced": cur_gear["item_name"] if cur_gear else None,
                    },
                    source="equipment.equip_if_upgrade",
                )
            except Exception:
                pass
        return {
            "equipped": True,
            "slot": chosen_slot,
            "item_name": ev.name,
            "score": ev.score,
            "replaced": cur_gear["item_name"] if cur_gear else None,
            "removed_conflicts": removed_conflicts,
            "evaluation": ev,
        }

    # ------------------------------------------------------------------
    # 4. Carry Limit (20 items) & Weight Limit Inventory Management
    # ------------------------------------------------------------------
    @staticmethod
    def is_false_empty_inventory_sync(
        lines: list[str],
        *,
        prior_snapshot: Optional[list[dict[str, Any]]] = None,
    ) -> bool:
        """Detect suspicious empty/'Nothing.' inventory output when carry count > 0 or snapshot exists."""
        cleaned = [strip_ansi(r).strip() for r in (lines or []) if strip_ansi(r).strip()]
        if not cleaned:
            return bool(prior_snapshot)
        header_cur: Optional[int] = None
        saw_nothing = False
        saw_real_item = False
        for clean in cleaned:
            low = clean.lower()
            m_c = CARRY_COUNT_RE.search(clean) or CARRY_PLAIN_RE.search(clean)
            m_w = WEIGHT_LIMIT_RE.search(clean)
            if m_c or m_w:
                if m_c:
                    header_cur = int(m_c.group(1))
                if "nothing" in low:
                    saw_nothing = True
                continue
            if low.startswith("you are carrying"):
                if "nothing" in low:
                    saw_nothing = True
                continue
            if low.rstrip(".!") in ("nothing", "nothing at all") or low in ("(empty)", "empty"):
                saw_nothing = True
                continue
            saw_real_item = True
        if header_cur is not None and header_cur > 0 and not saw_real_item:
            return True
        if saw_nothing and not saw_real_item and header_cur is None and bool(prior_snapshot):
            # Only treat bare "Nothing." (without header 0/M) as desync if prior snapshot was non-empty
            if any(not str(c).lower().startswith("you are carrying") for c in cleaned):
                return True
        return False

    def parse_inventory_output(self, lines: list[str]) -> InventorySnapshot:
        st = self.db.get_character_state()
        prior_snap = self.db.get_inventory_snapshot()
        carry_cur: Optional[int] = None
        header_carry_cur: Optional[int] = None
        carry_max: int = int(st.get("carrying_max") or 20)
        weight_cur: int = int(st.get("weight_cur") or 0)
        weight_max: Optional[int] = st.get("weight_max")
        inv_items: list[dict[str, str]] = []
        saw_nothing = False

        for raw in lines:
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            low = clean.lower()

            m_c = CARRY_COUNT_RE.search(clean) or CARRY_PLAIN_RE.search(clean)
            m_w = WEIGHT_LIMIT_RE.search(clean)
            if m_c or m_w:
                if m_c:
                    header_carry_cur = int(m_c.group(1))
                    carry_cur = header_carry_cur
                    carry_max = int(m_c.group(2))
                if m_w:
                    weight_cur = int(m_w.group(1))
                    weight_max = int(m_w.group(2) or m_w.group(3))
                if "nothing" in low:
                    saw_nothing = True
                continue

            if low.startswith("you are carrying"):
                if "nothing" in low:
                    saw_nothing = True
                    carry_cur = 0
                continue

            if low.rstrip(".!") in ("nothing", "nothing at all") or low in ("(empty)", "empty"):
                saw_nothing = True
                if header_carry_cur is None or header_carry_cur == 0:
                    carry_cur = 0
                continue

            # Regular carried item line
            inv_items.append(
                {
                    "name": clean,
                    "keyword": self.derive_item_keyword(clean),
                }
            )

        # False-empty desync guard: header says N>0 items carried or completely empty output
        desync = self.is_false_empty_inventory_sync(lines, prior_snapshot=prior_snap)
        if desync or (header_carry_cur is not None and header_carry_cur > 0 and not inv_items and saw_nothing):
            eff_count = header_carry_cur if header_carry_cur is not None else int(st.get("inventory_count") or len(prior_snap))
            kept_items = [
                {"name": str(it.get("name") or ""), "keyword": str(it.get("keyword") or self.derive_item_keyword(str(it.get("name") or "")))}
                for it in prior_snap
                if it.get("name")
            ]
            self.db.update_character_vitals(
                inventory_count=eff_count,
                carrying_max=carry_max,
                weight_cur=weight_cur,
                weight_max=weight_max,
            )
            return InventorySnapshot(
                carrying_count=eff_count,
                carrying_max=carry_max,
                weight_cur=weight_cur,
                weight_max=weight_max,
                items=kept_items,
            )

        if carry_cur is None:
            carry_cur = len(inv_items)

        self.db.update_character_vitals(
            inventory_count=carry_cur,
            carrying_max=carry_max,
            weight_cur=weight_cur,
            weight_max=weight_max,
        )
        self.db.set_inventory_snapshot(inv_items)
        return InventorySnapshot(
            carrying_count=carry_cur,
            carrying_max=carry_max,
            weight_cur=weight_cur,
            weight_max=weight_max,
            items=inv_items,
        )

    async def verify_inventory_item(
        self,
        item_name: str,
        item_keyword: str,
    ) -> dict[str, Any]:
        """Refresh inventory and verify the requested item appears in this response."""
        try:
            res = await self.gate.send(
                "inventory",
                cooldown_key="equipment:inventory_verify",
                respect_cooldown=False,
            )
        except FailedActionError as exc:
            return {"verified": False, "reason": str(exc), "items": []}

        if res.outcome != "ok" or not res.lines:
            return {
                "verified": False,
                "reason": "inventory_refresh_failed",
                "outcome": res.outcome,
                "items": [],
            }

        snapshot = self.parse_inventory_output(res.lines)
        target = strip_ansi(item_name or "").lower()
        target = re.sub(r"^\s*(?:a|an|the|some)\s+", "", target)
        target_tokens = [
            token for token in re.findall(r"[a-z0-9]+", target)
            if token not in {"a", "an", "the", "some", "of", "and"}
        ]
        keyword = re.sub(r"[^a-z0-9]+", "", str(item_keyword or "").lower())

        # Only lines from this fresh server response can establish presence.
        # parse_inventory_output may intentionally retain a prior snapshot on
        # a suspicious empty response, so that retained data is not proof.
        fresh_item_lines: list[str] = []
        for raw in res.lines:
            clean = strip_ansi(raw).strip()
            low = clean.lower()
            if not clean or CARRY_COUNT_RE.search(clean) or CARRY_PLAIN_RE.search(clean):
                continue
            if low.startswith("you are carrying"):
                continue
            if low.rstrip(".!") in ("nothing", "nothing at all") or low in ("(empty)", "empty"):
                continue
            if WEIGHT_LIMIT_RE.search(clean):
                continue
            fresh_item_lines.append(low)

        def matches(line: str) -> bool:
            # Catalogue descriptions can be more verbose than live inventory
            # names. Accept either the complete significant name or the
            # derived keyword, but only in a fresh inventory line.
            name_match = bool(target_tokens) and all(
                re.search(rf"\b{re.escape(token)}\b", line) for token in target_tokens
            )
            keyword_match = bool(keyword and re.search(rf"\b{re.escape(keyword)}\b", line))
            return name_match or keyword_match

        found = any(matches(line) for line in fresh_item_lines)
        return {
            "verified": found,
            "reason": "item_present" if found else "item_not_seen_in_inventory",
            "items": snapshot.items,
            "fresh_item_lines": fresh_item_lines,
        }

    def can_carry_more(self, additional_items: int = 1, additional_weight: int = 0) -> bool:
        st = self.db.get_character_state()
        c_cur = int(st.get("inventory_count") or 0)
        c_max = int(st.get("carrying_max") or 20)
        if (c_cur + additional_items) > c_max:
            return False
        w_cur = int(st.get("weight_cur") or 0)
        w_max = st.get("weight_max")
        if w_max is not None and (w_cur + additional_weight) > int(w_max):
            return False
        return True

    @staticmethod
    def _is_bag_item(name: str) -> bool:
        low = name.lower()
        return any(re.search(rf"\b{b}\b", low) for b in BAG_KEYWORDS)

    def _is_protected_item(self, name: str) -> bool:
        low = name.lower()
        if any(re.search(rf"\b{k}\b", low) for k in PROTECTED_KEEP_KEYWORDS):
            return True
        if self.db.is_item_kept(name):
            return True
        if self.is_item_nodrop(name):
            return True
        return False

    # ------------------------------------------------------------------
    # Merchant Economy Guards (Categories, Cash, Sell Cap, Refusal, CHA)
    # ------------------------------------------------------------------
    def _get_merchant_state(self, shop_key: str) -> dict[str, Any]:
        all_m = self.db.get_kv("merchant_sales_history", {})
        if not isinstance(all_m, dict):
            return {}
        entry = all_m.get(str(shop_key or "unknown"))
        return dict(entry) if isinstance(entry, dict) else {}

    def _set_merchant_state(self, shop_key: str, state: dict[str, Any]) -> None:
        all_m = self.db.get_kv("merchant_sales_history", {})
        root = dict(all_m) if isinstance(all_m, dict) else {}
        root[str(shop_key or "unknown")] = state
        self.db.set_kv("merchant_sales_history", root)

    def reset_merchant_session(self, shop_key: Optional[str] = None) -> None:
        """Reset per-shop sell copy counts and transient cash/refusal holds (e.g. on reset)."""
        if shop_key is None:
            self.db.set_kv("merchant_sales_history", {})
            return
        all_m = self.db.get_kv("merchant_sales_history", {})
        if isinstance(all_m, dict) and str(shop_key) in all_m:
            root = dict(all_m)
            root.pop(str(shop_key), None)
            self.db.set_kv("merchant_sales_history", root)

    def record_merchant_accepted_type(self, shop_key: str, item_type: str) -> None:
        t = str(item_type or "").strip().lower()
        if not t:
            return
        mstate = self._get_merchant_state(shop_key)
        accepted = list(mstate.get("accepted_types") or [])
        if t not in accepted:
            accepted.append(t)
        mstate["accepted_types"] = accepted
        self._set_merchant_state(shop_key, mstate)

    def record_merchant_refusal(
        self,
        shop_key: str,
        item_name: str,
        *,
        reason: str,
        item_type: Optional[str] = None,
        ttl_sec: float = 600.0,
    ) -> None:
        mstate = self._get_merchant_state(shop_key)
        refused = dict(mstate.get("refused_offers") or {})
        now = self._now_utc()
        refused[self._normalize_item_tag(item_name)] = {
            "reason": reason,
            "until": now + float(ttl_sec),
        }
        if item_type:
            itype = str(item_type).strip().lower()
            refused[f"type:{itype}"] = {
                "reason": reason,
                "until": now + float(ttl_sec),
            }
        mstate["refused_offers"] = refused
        self._set_merchant_state(shop_key, mstate)

    def record_shop_price_quote(
        self,
        shop_key: str,
        item_name: str,
        price: int,
        currency: str = "gold",
        *,
        price_kind: str = "buy",
        charisma: Optional[int] = None,
    ) -> None:
        """Track buy vs sell prices separately, keyed by shop, item, and observed charisma."""
        st = self.db.get_character_state()
        cha = charisma if charisma is not None else st.get("charisma")
        all_q = self.db.get_kv("merchant_price_quotes", {})
        root = dict(all_q) if isinstance(all_q, dict) else {}
        shop_q = dict(root.get(str(shop_key or "unknown")) or {})
        norm = self._normalize_item_tag(item_name)
        kind = "sell" if str(price_kind).lower() == "sell" else "buy"
        key = f"{kind}:{norm}"
        quotes = list(shop_q.get(key) or [])
        quotes.append(
            {
                "price": int(price),
                "currency": str(currency or "gold").lower(),
                "copper": normalize_currency_to_copper(int(price), currency),
                "charisma": int(cha) if cha is not None else None,
                "ts": self._now_utc(),
            }
        )
        shop_q[key] = quotes[-10:]
        root[str(shop_key or "unknown")] = shop_q
        self.db.set_kv("merchant_price_quotes", root)

    def get_shop_price_quote(
        self,
        shop_key: str,
        item_name: str,
        *,
        price_kind: str = "buy",
        charisma: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        all_q = self.db.get_kv("merchant_price_quotes", {})
        if not isinstance(all_q, dict):
            return None
        shop_q = all_q.get(str(shop_key or "unknown"))
        if not isinstance(shop_q, dict):
            return None
        kind = "sell" if str(price_kind).lower() == "sell" else "buy"
        quotes = shop_q.get(f"{kind}:{self._normalize_item_tag(item_name)}") or []
        if not quotes:
            return None
        if charisma is not None:
            for q in reversed(quotes):
                if q.get("charisma") == int(charisma):
                    return dict(q)
        return dict(quotes[-1])

    def can_sell_to_merchant(
        self,
        shop_key: str,
        item_name: str,
        *,
        item_type: Optional[str] = None,
        max_copies: int = 2,
    ) -> tuple[bool, str]:
        if self.is_item_nodrop(item_name):
            return False, "nodrop_blocked"
        mstate = self._get_merchant_state(shop_key)
        now = self._now_utc()
        cash_until = mstate.get("cash_exhausted_until")
        if isinstance(cash_until, (int, float)) and now < float(cash_until):
            return False, "merchant_cash_exhausted"
        refused = mstate.get("refused_offers") or {}
        norm = self._normalize_item_tag(item_name)
        if norm in refused:
            until = refused[norm].get("until", 0)
            if now < float(until):
                return False, f"merchant_refused_item:{refused[norm].get('reason', 'refused')}"
        itype = str(item_type or "").strip().lower()
        if itype and f"type:{itype}" in refused:
            until = refused[f"type:{itype}"].get("until", 0)
            if now < float(until):
                return False, f"merchant_refused_type:{itype}"
        accepted = mstate.get("accepted_types")
        if itype and isinstance(accepted, list) and accepted and itype not in [str(x).lower() for x in accepted]:
            return False, f"merchant_type_mismatch:{itype}"
        sold_counts = mstate.get("sold_counts") or {}
        if int(sold_counts.get(norm, 0)) >= max(1, int(max_copies)):
            return False, f"merchant_sell_cap_reached:{max_copies}"
        return True, "ok"

    async def sell_item_to_merchant(
        self,
        shop_key: str,
        item_name: str,
        item_keyword: str,
        *,
        item_type: Optional[str] = None,
        max_copies: int = 2,
    ) -> dict[str, Any]:
        """Sell an item using category/cash/copy-cap/nodrop/CHA guards and confirmed coin credit."""
        ok_can, why_can = self.can_sell_to_merchant(
            shop_key, item_name, item_type=item_type, max_copies=max_copies
        )
        if not ok_can:
            return {"sold": False, "reason": why_can, "item_name": item_name}

        try:
            sres = await self.gate.send(
                f"sell {item_keyword}",
                cooldown_key=f"equipment:sell:{item_keyword}",
            )
        except FailedActionError as exc:
            return {"sold": False, "reason": str(exc), "item_name": item_name}

        joined = "\n".join(strip_ansi(l) for l in (sres.lines or []))
        if _NODROP_RESPONSE_RE.search(joined):
            self.mark_item_nodrop(item_name, reason=joined.strip()[:120] or "cursed_nodrop")
            return {"sold": False, "reason": "nodrop", "item_name": item_name}

        if SHOP_LOW_CASH_RE.search(joined):
            mstate = self._get_merchant_state(shop_key)
            mstate["cash_exhausted_until"] = self._now_utc() + 600.0
            self._set_merchant_state(shop_key, mstate)
            return {"sold": False, "reason": "merchant_low_cash", "item_name": item_name}

        if SHOP_SELL_REFUSE_RE.search(joined):
            ref_type = item_type if (item_type and str(item_type).lower() in joined.lower()) else None
            self.record_merchant_refusal(
                shop_key,
                item_name,
                reason=joined.strip()[:120] or "refused",
                item_type=ref_type,
            )
            return {"sold": False, "reason": "merchant_refused", "item_name": item_name}

        if sres.outcome != "ok":
            return {"sold": False, "reason": sres.failure_reason or sres.outcome, "item_name": item_name}

        if not SHOP_SELL_CONFIRM_RE.search(joined):
            return {"sold": False, "reason": "unconfirmed_sell_response", "item_name": item_name, "lines": sres.lines}

        copper_gained = 0
        sale_price = 0
        sale_cur = "copper"
        m_coin = re.search(
            r"(?:for\s+|(?:gives|hands)\s+you\s+)([\d,]+)\s+(copper|silver|electrum|gold|platinum)(?:\s+coins?)?\b",
            joined,
            re.IGNORECASE,
        )
        if m_coin:
            sale_price = int(m_coin.group(1).replace(",", ""))
            sale_cur = m_coin.group(2).lower()
            copper_gained = normalize_currency_to_copper(sale_price, sale_cur)
            cur_c = int(self.db.get_character_state().get("total_copper") or 0)
            self.db.update_character_vitals(total_copper=cur_c + copper_gained)
            self.record_shop_price_quote(
                shop_key,
                item_name,
                sale_price,
                sale_cur,
                price_kind="sell",
            )

        if copper_gained <= 0:
            # Sale is confirmed but the payout amount is missing or unparseable.
            # Prevent subsequent purchases from trusting a stale wallet balance.
            self.db.set_kv(
                "wallet_reconciliation_required",
                {
                    "reason": "sale_payout_unavailable",
                    "item_name": item_name,
                    "observed_balance": int(self.db.get_character_state().get("total_copper") or 0),
                },
            )

        mstate = self._get_merchant_state(shop_key)
        sold_counts = dict(mstate.get("sold_counts") or {})
        norm = self._normalize_item_tag(item_name)
        sold_counts[norm] = int(sold_counts.get(norm, 0)) + 1
        mstate["sold_counts"] = sold_counts
        if item_type:
            accepted = list(mstate.get("accepted_types") or [])
            if str(item_type).lower() not in accepted:
                accepted.append(str(item_type).lower())
            mstate["accepted_types"] = accepted
        self._set_merchant_state(shop_key, mstate)
        return {
            "sold": True,
            "item_name": item_name,
            "copper_gained": copper_gained,
            "price": sale_price,
            "currency": sale_cur,
            "lines": sres.lines,
        }

    async def buy_shop_item_guarded(
        self,
        shop_key: str,
        item_name: str,
        item_keyword: str,
        *,
        expected_price: Optional[int] = None,
        currency: str = "gold",
        cooldown_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Buy using `buy_exact`, handle CHA-shifted `can't afford` via `list` refresh, and confirm purchase."""
        stale_wallet = self.db.get_kv("wallet_reconciliation_required")
        if stale_wallet:
            return {
                "bought": False,
                "reason": "wallet_reconciliation_required",
                "item_name": item_name,
                "wallet_reconciliation": stale_wallet,
            }
        mstate = self._get_merchant_state(shop_key)
        refused = mstate.get("refused_offers") or {}
        norm = self._normalize_item_tag(item_name)
        if norm in refused and self._now_utc() < float(refused[norm].get("until", 0)):
            return {
                "bought": False,
                "reason": f"buy_backoff:{refused[norm].get('reason', 'refused')}",
                "item_name": item_name,
            }

        cd_key = cooldown_key or f"equipment:buy:{item_keyword}"
        try:
            bres, cmd_used, shop_closed = await execute_buy_exact(
                self.gate,
                item_name,
                item_keyword,
                cooldown_key=cd_key,
            )
        except FailedActionError as exc:
            return {"bought": False, "reason": str(exc), "item_name": item_name}

        if shop_closed:
            self.record_merchant_refusal(shop_key, item_name, reason="shop_closed", ttl_sec=180.0)
            return {"bought": False, "reason": "shop_closed", "command": cmd_used, "item_name": item_name}

        if bres is None:
            return {
                "bought": False,
                "reason": "buy_failed",
                "command": cmd_used,
                "item_name": item_name,
            }

        joined = "\n".join(strip_ansi(l) for l in (bres.lines or []))
        if SHOP_BUY_REFUSE_RE.search(joined):
            if "afford" in joined.lower() or "enough money" in joined.lower() or "enough gold" in joined.lower():
                # CHA / level affects shop cost: refresh `list` once and enter backoff instead of spinning
                try:
                    lres = await self.gate.send(
                        "list",
                        cooldown_key=f"equipment:list_refresh:{shop_key}",
                        respect_cooldown=False,
                    )
                    if lres.outcome == "ok" and lres.lines:
                        cha = self.db.get_character_state().get("charisma")
                        for ln in lres.lines:
                            pm = re.search(
                                r"([\d,]+)\s+(copper|silver|electrum|gold|platinum)",
                                strip_ansi(ln),
                                re.IGNORECASE,
                            )
                            if pm and (norm in ln.lower() or item_keyword.lower() in ln.lower()):
                                new_p = int(pm.group(1).replace(",", ""))
                                new_c = pm.group(2).lower()
                                self.db.upsert_shop_item(
                                    shop_key,
                                    item_name,
                                    new_p,
                                    new_c,
                                    None,
                                    None,
                                    strip_ansi(ln).strip(),
                                    charisma_seen=cha,
                                )
                                self.record_shop_price_quote(
                                    shop_key,
                                    item_name,
                                    new_p,
                                    new_c,
                                    price_kind="buy",
                                    charisma=cha,
                                )
                                break
                except FailedActionError:
                    pass
                self.record_merchant_refusal(shop_key, item_name, reason="cant_afford", ttl_sec=300.0)
                return {"bought": False, "reason": "cant_afford", "command": cmd_used, "item_name": item_name}
            self.record_merchant_refusal(shop_key, item_name, reason=joined.strip()[:120] or "refused", ttl_sec=600.0)
            return {"bought": False, "reason": "merchant_refused", "command": cmd_used, "item_name": item_name}

        if bres.outcome != "ok":
            return {
                "bought": False,
                "reason": bres.failure_reason or bres.outcome,
                "command": cmd_used,
                "item_name": item_name,
            }

        confirmation_lines = [
            strip_ansi(line).strip()
            for line in (bres.lines or [])
            if SHOP_BUY_CONFIRM_RE.search(strip_ansi(line))
        ]
        item_tag = re.sub(r"[^a-z0-9]+", "", str(item_keyword or "").lower())
        item_name_tokens = [
            token for token in re.findall(r"[a-z0-9]+", item_name.lower())
            if token not in {"a", "an", "the", "some", "of", "and"}
        ]
        # Match the requested item as the direct object of the buy/handoff
        # verb. A later mention (e.g. "hands you a receipt for a backpack")
        # is not evidence that the backpack itself was delivered.
        handoff_prefix_re = re.compile(
            r"\b(?:you\s+buy|you\s+now\s+have|hands\s+you|gives\s+you|you\s+receive)\s+"
            r"(?P<object>[^.!?\r\n]+)",
            re.IGNORECASE,
        )
        non_item_handoff = {"receipt", "bill", "note", "paper", "change", "coin", "coins", "gold", "silver", "copper", "electrum", "platinum", "token"}
        confirmed_item_line = False
        for line in confirmation_lines:
            match = handoff_prefix_re.search(line)
            if not match:
                continue
            object_text = re.sub(
                r"\s+for\s+[\d,]+\s+(?:copper|silver|electrum|gold|platinum|coins?)\b.*$",
                "",
                match.group("object"),
                flags=re.IGNORECASE,
            ).strip(" ,;:")
            object_text = re.sub(r"^(?:a|an|the|some)\s+", "", object_text, flags=re.IGNORECASE)
            object_tokens = re.findall(r"[a-z0-9]+", object_text.lower())
            if not object_tokens or object_tokens[0] in non_item_handoff:
                continue
            keyword_match = bool(item_tag and item_tag in object_tokens)
            name_match = len(item_name_tokens) >= 2 and all(token in object_tokens for token in item_name_tokens)
            if keyword_match or name_match:
                confirmed_item_line = True
                break
        if not confirmed_item_line:
            return {
                "bought": False,
                "reason": "unconfirmed_buy_response",
                "command": cmd_used,
                "item_name": item_name,
                "lines": bres.lines,
            }

        paid_copper = 0
        m_paid = re.search(
            r"for\s+([\d,]+)\s+(copper|silver|electrum|gold|platinum)",
            joined,
            re.IGNORECASE,
        )
        if m_paid:
            p_amt = int(m_paid.group(1).replace(",", ""))
            p_cur = m_paid.group(2).lower()
            paid_copper = normalize_currency_to_copper(p_amt, p_cur)
            self.record_shop_price_quote(shop_key, item_name, p_amt, p_cur, price_kind="buy")
        elif expected_price is not None and int(expected_price) > 0:
            paid_copper = normalize_currency_to_copper(int(expected_price), currency)
            self.record_shop_price_quote(shop_key, item_name, int(expected_price), currency, price_kind="buy")

        wallet_reconciliation_required = False
        if paid_copper <= 0:
            # The handoff is confirmed, but without a usable debit we cannot
            # safely keep the cached wallet authoritative.
            wallet_reconciliation_required = True
            self.db.set_kv(
                "wallet_reconciliation_required",
                {
                    "reason": "purchase_price_unavailable",
                    "item_name": item_name,
                    "observed_balance": int(self.db.get_character_state().get("total_copper") or 0),
                },
            )
        else:
            cur_c = int(self.db.get_character_state().get("total_copper") or 0)
            if cur_c >= paid_copper:
                self.db.update_character_vitals(total_copper=cur_c - paid_copper)
                self.db.set_kv("wallet_reconciliation_required", None)
            else:
                # A confirmed debit larger than our local balance proves that
                # the cached wallet is stale. Do not leave it looking trusted.
                wallet_reconciliation_required = True
                self.db.set_kv(
                    "wallet_reconciliation_required",
                    {
                        "reason": "local_balance_below_confirmed_purchase_cost",
                        "item_name": item_name,
                        "paid_copper": paid_copper,
                        "observed_balance": cur_c,
                    },
                )

        return {
            "bought": True,
            "command": cmd_used,
            "item_name": item_name,
            "paid_copper": paid_copper,
            "wallet_reconciliation_required": wallet_reconciliation_required,
            "lines": bres.lines,
        }

    async def manage_carry_and_weight(
        self,
        *,
        inventory_lines: Optional[list[str]] = None,
        mapper: Optional[Any] = None,
        carry_trigger_threshold: int = 18,
    ) -> dict[str, Any]:
        """Buy/use bags, stow spare gear, and sell junk to respect the 20-item & weight limits."""
        if inventory_lines is None:
            try:
                ires = await self.gate.send("inventory", cooldown_key="equipment:inventory")
                inventory_lines = ires.lines if ires.outcome == "ok" else []
            except FailedActionError:
                inventory_lines = []

        snap = self.parse_inventory_output(inventory_lines)
        eff_trigger = (
            min(carry_trigger_threshold, snap.carrying_max)
            if snap.carrying_max >= 8
            else max(1, snap.carrying_max)
        )
        eff_target_after = max(1, eff_trigger - (4 if snap.carrying_max >= 10 else 1))
        over_carry = snap.carrying_count >= eff_trigger
        over_weight = snap.weight_max is not None and snap.weight_cur >= int(snap.weight_max * 0.9)

        if not over_carry and not over_weight:
            self._carry_noop_backoff_until = self._clock() + 60.0
            return {
                "action_taken": False,
                "carrying": f"{snap.carrying_count}/{snap.carrying_max}",
                "weight": f"{snap.weight_cur}/{snap.weight_max}",
            }

        bag_item = next((it for it in snap.items if self._is_bag_item(it["name"])), None)
        stowed: list[str] = []
        sold: list[str] = []
        bought_bag: Optional[str] = None

        # Locate shops in DB
        shop_rows = self.db.conn.execute("SELECT * FROM shops").fetchall()

        # If no bag in inventory, try to buy a bag from a known shop via buy_shop_item_guarded
        if bag_item is None and shop_rows:
            bag_shop_items = self.db.conn.execute(
                """
                SELECT si.*, s.room_key
                FROM shop_items si
                JOIN shops s ON s.shop_key = si.shop_key
                ORDER BY si.price ASC
                """
            ).fetchall()
            bag_offer = next((r for r in bag_shop_items if self._is_bag_item(r["item_name"])), None)
            if bag_offer and bag_offer["room_key"]:
                moved = await self._travel_to_room(bag_offer["room_key"], mapper=mapper)
                if moved:
                    b_kw = self.derive_item_keyword(bag_offer["item_name"])
                    bres = await self.buy_shop_item_guarded(
                        str(bag_offer["shop_key"]),
                        str(bag_offer["item_name"]),
                        b_kw,
                        expected_price=bag_offer["price"],
                        currency=str(bag_offer["currency"] or "gold"),
                        cooldown_key=f"equipment:buy:{b_kw}",
                    )
                    if bres.get("bought"):
                        bought_bag = bag_offer["item_name"]
                        bag_item = {"name": bag_offer["item_name"], "keyword": b_kw}

        # Stow spare wearable gear inside bag
        equipped_names = {g["item_name"].lower() for g in self.db.get_equipped_gear()}
        for it in list(snap.items):
            if snap.carrying_count < max(1, eff_target_after) and not over_weight:
                break
            if bag_item and it["name"] == bag_item["name"]:
                continue
            if self._is_protected_item(it["name"]):
                continue
            if it["name"].lower() in equipped_names:
                continue

            # Check if item is a known wearable/spare upgrade to keep in bag, else candidate junk to sell
            db_matches = self.db.find_items_by_name_or_keyword(it["name"])
            is_spare_gear = any(
                normalize_wear_slot(m.get("wear_location"), m.get("item_type")) is not None
                and self.score_item(m).score > 0
                for m in db_matches
            )

            if bag_item is not None and is_spare_gear:
                try:
                    pres = await self.gate.send(
                        f"put {it['keyword']} {bag_item['keyword']}",
                        cooldown_key=f"equipment:put:{it['keyword']}",
                    )
                    if pres.outcome == "ok":
                        stowed.append(it["name"])
                        snap.carrying_count = max(0, snap.carrying_count - 1)
                except FailedActionError:
                    pass

        # Sell remaining non-protected junk at nearest verified shop if still near/over limit
        if (snap.carrying_count >= eff_trigger or over_weight) and shop_rows:
            st_shop = self.db.get_character_state()
            cur_key = st_shop.get("room_key")
            chosen_shop_room: Optional[str] = None
            chosen_shop_key: Optional[str] = None
            best_len = 10**9
            char_lvl = self._char_level_for_path(st_shop)
            now_utc = self._now_utc()
            for sr in shop_rows:
                r_key = sr["room_key"]
                if not r_key:
                    continue
                if r_key == cur_key:
                    chosen_shop_room = r_key
                    chosen_shop_key = str(sr["shop_key"])
                    best_len = 0
                    break
                p = (
                    find_shortest_path(
                        self.db,
                        cur_key,
                        r_key,
                        avoid_dangerous=True,
                        char_level=char_lvl,
                        now_utc=now_utc,
                    )
                    if cur_key
                    else None
                )
                if p is not None and len(p) < best_len:
                    best_len = len(p)
                    chosen_shop_room = r_key
                    chosen_shop_key = str(sr["shop_key"])

            if chosen_shop_room and chosen_shop_key and await self._travel_to_room(chosen_shop_room, mapper=mapper):
                for it in list(snap.items):
                    if snap.carrying_count <= eff_target_after:
                        break
                    if it["name"] in stowed or (bag_item and it["name"] == bag_item["name"]):
                        continue
                    if self._is_protected_item(it["name"]) or it["name"].lower() in equipped_names:
                        continue
                    db_matches = self.db.find_items_by_name_or_keyword(it["name"])
                    inferred_type = next(
                        (str(m.get("item_type")) for m in db_matches if m.get("item_type")),
                        None,
                    )
                    s_out = await self.sell_item_to_merchant(
                        chosen_shop_key,
                        it["name"],
                        it["keyword"],
                        item_type=inferred_type,
                        max_copies=10,
                    )
                    if s_out.get("sold"):
                        sold.append(it["name"])
                        snap.carrying_count = max(0, snap.carrying_count - 1)
                    elif s_out.get("reason") == "merchant_low_cash":
                        break

        # If carry is STILL full/over weight and no bag/shop could clear unprotected items (e.g. duplicate loot before Knat shops are mapped), drop excess duplicate copies only
        dropped: list[str] = []
        if snap.carrying_count >= eff_trigger or over_weight:
            name_counts: dict[str, int] = {}
            for it in snap.items:
                low_nm = it["name"].lower()
                name_counts[low_nm] = name_counts.get(low_nm, 0) + 1
            for it in list(snap.items):
                if snap.carrying_count <= eff_target_after and not over_weight:
                    break
                if it["name"] in stowed or it["name"] in sold or (bag_item and it["name"] == bag_item["name"]):
                    continue
                if self._is_protected_item(it["name"]) or it["name"].lower() in equipped_names:
                    continue
                low_nm = it["name"].lower()
                if name_counts.get(low_nm, 0) < 2:
                    continue
                try:
                    dres = await self.gate.send(
                        f"drop {it['keyword']}",
                        cooldown_key=f"equipment:drop:{it['keyword']}",
                    )
                    if dres.outcome == "ok":
                        dropped.append(it["name"])
                        name_counts[low_nm] -= 1
                        snap.carrying_count = max(0, snap.carrying_count - 1)
                        over_weight = False
                except FailedActionError:
                    pass

        self.db.update_character_vitals(inventory_count=min(snap.carrying_count, snap.carrying_max))
        if not stowed and not sold and not bought_bag and not dropped:
            self._carry_noop_backoff_until = self._clock() + 120.0
        else:
            self._carry_noop_backoff_until = 0.0
        return {
            "action_taken": bool(bought_bag or stowed or sold or dropped),
            "bought_bag": bought_bag,
            "stowed": stowed,
            "sold": sold,
            "dropped": dropped,
            "carrying_after": min(snap.carrying_count, snap.carrying_max),
            "carrying_max": snap.carrying_max,
        }

    async def _travel_to_room(self, dest_room_key: str, *, mapper: Optional[Any] = None) -> bool:
        st_cur = self.db.get_character_state()
        cur_key = st_cur.get("room_key")
        if cur_key == dest_room_key:
            return True
        if not cur_key:
            return False
        path = find_shortest_path(
            self.db,
            cur_key,
            dest_room_key,
            avoid_dangerous=True,
            char_level=self._char_level_for_path(st_cur),
            now_utc=self._now_utc(),
        )
        if not path:
            return False
        for idx, (direction, next_key) in enumerate(path):
            if mapper is not None:
                ok, _ = await mapper.step_move(direction, expected_to_key=next_key)
                if not ok:
                    return False
            else:
                try:
                    res = await self.gate.send(direction, cooldown_key=f"equipment:move:{direction}:{idx}")
                except FailedActionError:
                    return False
                if res.outcome != "ok":
                    return False
                dest_room = self.db.get_room(next_key)
                if dest_room:
                    self.db.update_character_vitals(
                        room_key=next_key,
                        room_vnum=dest_room["vnum"],
                        room_title=dest_room["title"],
                        room_area=dest_room["area"],
                    )
        return True

    # ------------------------------------------------------------------
    # 5. Prioritised Want-List, Per-Slot Gear Wishlist & Safe Loot Identify
    # ------------------------------------------------------------------
    def _estimate_mob_drop_chance(self, mob_name: str, drop_count: int) -> float:
        row = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM kill_history WHERE LOWER(mob_name) = LOWER(?)",
            (mob_name.strip(),),
        ).fetchone()
        kills = int(row["c"]) if row else 0
        if kills > 0:
            return round(min(1.0, float(drop_count) / float(kills)), 4)
        return round(min(1.0, 1.0 / max(1.0, float(drop_count))), 4)

    def _estimate_mob_difficulty(self, mob_name: str) -> str:
        ds = self.db.get_mob_danger_stats(mob_name)
        if ds:
            score = float(ds.get("danger_score") or 0.0)
            if score >= 6.0 or ds.get("is_boss"):
                return f"Boss/Hard ({score:.1f})"
            if score >= 3.0:
                return f"Moderate ({score:.1f})"
            return f"Easy ({score:.1f})"
        mob_row = self.db.conn.execute(
            "SELECT consider_text FROM mobs WHERE LOWER(name) = LOWER(?)",
            (mob_name.strip(),),
        ).fetchone()
        if mob_row and mob_row["consider_text"]:
            low = mob_row["consider_text"].lower()
            if any(w in low for w in ("kill you", "much tougher", "lot tougher", "mad")):
                return "High/Boss"
            if any(w in low for w in ("tough", "challenge")):
                return "Moderate"
        return "Normal"

    def _is_phase_gating_active(self, respect_phase: bool = False) -> bool:
        return bool(respect_phase or self.db.get_kv("catalogue_phase_gating_enabled"))

    @staticmethod
    def _parse_catalog_suggested_level(raw: Any) -> Optional[int]:
        if raw is None:
            return None
        m = re.search(r"\d+", str(raw))
        return int(m.group(0)) if m else None

    @staticmethod
    def _weapon_hit_dam_sum(item: dict[str, Any]) -> Optional[int]:
        found = False
        total = 0
        for raw_label, raw_val in (item.get("stats") or []):
            label = str(raw_label).strip().lower()
            if (
                "hitroll" in label
                or "hit roll" in label
                or label == "hit"
                or "damroll" in label
                or "damage roll" in label
                or label == "dam"
            ):
                m_num = re.search(r"-?\d+", str(raw_val))
                if m_num:
                    found = True
                    total += int(m_num.group(0))
        return total if found else None

    def build_gear_wishlist(self, *, respect_phase: bool = False) -> list[dict[str, Any]]:
        """Per-slot gap analysis across item_stats, mob_drops, shop_items, and quest_catalog."""
        if self._is_phase_gating_active(respect_phase) and self.catalogue is not None:
            phase = self.catalogue.get_bracket_phase()
            if phase == "learning":
                self._record_data_gate_skip("gear_wishlist", "skipped: catalogue phase is learning")
                return []
        char_lvl = int((self.db.get_character_state().get("level")) or 1)
        equipped_by_slot = {
            g["slot"].lower(): g for g in self.db.get_equipped_gear()
        }
        all_items = self.db.conn.execute("SELECT * FROM items").fetchall()
        item_evals_by_name: dict[str, ItemEvaluation] = {}
        item_hit_dam_by_key: dict[str, Optional[int]] = {}
        for it_row in all_items:
            full = self.db.get_item_with_stats(it_row["item_key"])
            if not full:
                continue
            ev = self.score_item(full)
            if ev.identified and ev.usable and ev.slot:
                if ev.item_key:
                    item_hit_dam_by_key[ev.item_key] = self._weapon_hit_dam_sum(full)
                prev = item_evals_by_name.get(ev.name.lower())
                if prev is None or ev.score > prev.score:
                    item_evals_by_name[ev.name.lower()] = ev

        candidates: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str]] = set()

        def _weapon_hd_blocked(ev_obj: ItemEvaluation, slot_name: str) -> bool:
            if slot_name not in ("wield", "dual_wield") or "wield" not in equipped_by_slot:
                return False
            hd = item_hit_dam_by_key.get(ev_obj.item_key or "")
            return hd is not None and hd < 0

        def _effective_slot_score(slot_name: str) -> float:
            s_low = slot_name.lower()
            if s_low in PAIRED_EQUIP_SLOTS:
                g1 = equipped_by_slot.get(s_low)
                g2 = equipped_by_slot.get(f"{s_low}_2")
                if g1 is None or g2 is None:
                    return 0.0
                return min(float(g1["score"]), float(g2["score"]))
            g = equipped_by_slot.get(s_low)
            return float(g["score"]) if g is not None else 0.0

        # 1. Mob drops
        for row in self.db.conn.execute(
            "SELECT mob_name, item_name, drop_count FROM mob_drops"
        ).fetchall():
            iname = row["item_name"]
            ev = item_evals_by_name.get(iname.lower())
            if ev is None:
                continue
            slot = (ev.slot or "").lower()
            if _weapon_hd_blocked(ev, slot):
                continue
            eq_score = _effective_slot_score(slot)
            upgrade = round(ev.score - eq_score, 3)
            if upgrade <= 0:
                continue
            spawn = self.db.conn.execute(
                "SELECT area, room_key FROM mob_spawns WHERE LOWER(mob_name) = LOWER(?) ORDER BY seen_count DESC LIMIT 1",
                (row["mob_name"],),
            ).fetchone()
            area = spawn["area"] if spawn else None
            rkey = spawn["room_key"] if spawn else None
            key = (ev.name.lower(), "mob_drop", row["mob_name"].lower())
            if key in seen_keys:
                continue
            seen_keys.add(key)
            candidates.append(
                {
                    "item_name": ev.name,
                    "item_key": ev.item_key,
                    "slot": slot,
                    "equipped_score": eq_score,
                    "candidate_score": ev.score,
                    "upgrade_value": upgrade,
                    "source_type": "mob_drop",
                    "source_name": row["mob_name"],
                    "area": area,
                    "difficulty": self._estimate_mob_difficulty(row["mob_name"]),
                    "drop_chance": self._estimate_mob_drop_chance(row["mob_name"], int(row["drop_count"] or 1)),
                    "room_key": rkey,
                }
            )

        # 2. Shop items
        for row in self.db.conn.execute(
            """
            SELECT si.item_name, si.price, si.currency, s.shop_key, s.shopkeeper, s.area, s.room_key
            FROM shop_items si
            JOIN shops s ON s.shop_key = si.shop_key
            """
        ).fetchall():
            iname = row["item_name"]
            ev = item_evals_by_name.get(iname.lower())
            if ev is None:
                continue
            slot = (ev.slot or "").lower()
            if _weapon_hd_blocked(ev, slot):
                continue
            eq_score = _effective_slot_score(slot)
            upgrade = round(ev.score - eq_score, 3)
            if upgrade <= 0:
                continue
            key = (ev.name.lower(), "shop", row["shopkeeper"].lower())
            if key in seen_keys:
                continue
            seen_keys.add(key)
            candidates.append(
                {
                    "item_name": ev.name,
                    "item_key": ev.item_key,
                    "slot": slot,
                    "equipped_score": eq_score,
                    "candidate_score": ev.score,
                    "upgrade_value": upgrade,
                    "source_type": "shop",
                    "source_name": f"{row['shopkeeper']} ({row['price']} {row['currency']})",
                    "shop_key": row["shop_key"],
                    "area": row["area"],
                    "difficulty": "Safe (Shop)",
                    "drop_chance": 1.0,
                    "room_key": row["room_key"],
                }
            )

        # 3. Quest rewards from quest_catalog (`Equipment` ratings & notes)
        for q in self.db.get_quest_catalog():
            if not int(q.get("puzzle_solvable", 1)) or int(q.get("needs_review") or 0) == 1:
                continue
            existing_q = self.db.get_quest(q["title"]) or self.db.get_quest(q["keyword"])
            if existing_q and str(existing_q.get("status") or "").lower() in (
                "completed",
                "abandoned",
                "needs_review",
            ):
                continue
            sug_lvl = self._parse_catalog_suggested_level(q.get("suggested_level"))
            in_prog_q = bool(existing_q and str(existing_q.get("status") or "").lower() in ("in_progress", "active"))
            if sug_lvl is not None and sug_lvl > char_lvl and not in_prog_q:
                continue
            eq_r = q.get("equipment_rating")
            eq_note = q.get("equipment_note") or ""
            rank = self.db.get_rating_rank(eq_r) if eq_r else None
            if not eq_r and not eq_note:
                continue
            # Match named item if referenced in note/story, else register quest reward upgrade
            matched_ev: Optional[ItemEvaluation] = None
            hay = f"{eq_note} {q.get('story_text') or ''}".lower()
            for iname_low, ev in item_evals_by_name.items():
                if iname_low in hay:
                    matched_ev = ev
                    break
            if matched_ev is not None:
                slot = (matched_ev.slot or "quest").lower()
                if _weapon_hd_blocked(matched_ev, slot):
                    continue
                eq_score = _effective_slot_score(slot)
                cand_score = matched_ev.score
                item_label = matched_ev.name
                item_k = matched_ev.item_key
            elif rank is not None and rank >= 3:
                slot = "quest_reward"
                eq_score = 0.0
                cand_score = float(rank) * 20.0
                item_label = f"{q['title']} Quest Reward"
                item_k = None
            else:
                continue
            upgrade = round(cand_score - eq_score, 3)
            if upgrade <= 0:
                continue
            key = (item_label.lower(), "quest", q["title"].lower())
            if key in seen_keys:
                continue
            seen_keys.add(key)
            candidates.append(
                {
                    "item_name": item_label,
                    "item_key": item_k,
                    "slot": slot,
                    "equipped_score": eq_score,
                    "candidate_score": cand_score,
                    "upgrade_value": upgrade,
                    "source_type": "quest",
                    "source_name": q["title"],
                    "area": q.get("keyword") or q["title"],
                    "difficulty": str(q.get("difficulty") or q.get("overall_rating") or "Unknown"),
                    "drop_chance": 1.0,
                    "room_key": None,
                }
            )

        # 4. Standalone identified items in item_stats with origin info or high score
        known_names = {c["item_name"].lower() for c in candidates}
        for iname_low, ev in item_evals_by_name.items():
            if iname_low in known_names:
                continue
            slot = (ev.slot or "").lower()
            if _weapon_hd_blocked(ev, slot):
                continue
            eq_score = _effective_slot_score(slot)
            upgrade = round(ev.score - eq_score, 3)
            if upgrade <= 0:
                continue
            it_row = self.db.conn.execute(
                "SELECT origin_mob, origin_room_key FROM items WHERE item_key = ?",
                (ev.item_key,),
            ).fetchone()
            orig_mob = it_row["origin_mob"] if it_row else None
            orig_room = it_row["origin_room_key"] if it_row else None
            candidates.append(
                {
                    "item_name": ev.name,
                    "item_key": ev.item_key,
                    "slot": slot,
                    "equipped_score": eq_score,
                    "candidate_score": ev.score,
                    "upgrade_value": upgrade,
                    "source_type": "mob_drop" if orig_mob else "catalog_item",
                    "source_name": orig_mob or "item_stats",
                    "area": None,
                    "difficulty": self._estimate_mob_difficulty(orig_mob) if orig_mob else "Unknown",
                    "drop_chance": 1.0 if not orig_mob else self._estimate_mob_drop_chance(orig_mob, 1),
                    "room_key": orig_room,
                }
            )

        candidates.sort(key=lambda c: (c["upgrade_value"], c["candidate_score"]), reverse=True)
        self.db.replace_gear_wishlist(candidates)
        return self.db.get_gear_wishlist()

    def refresh_want_list(self) -> list[dict[str, Any]]:
        wishlist = self.build_gear_wishlist()
        equipped_names = {g["item_name"].lower() for g in self.db.get_equipped_gear()}
        want_entries: list[dict[str, Any]] = []
        for w in wishlist:
            src_t = w["source_type"]
            if src_t not in ("mob_drop", "shop", "quest"):
                continue
            want_entries.append(
                {
                    "item_name": w["item_name"],
                    "item_key": w.get("item_key"),
                    "slot": w["slot"],
                    "score": w["candidate_score"],
                    "source_type": src_t,
                    "source_detail": f"{w['source_type']}:{w.get('source_name') or 'unknown'}",
                    "acquired": w["item_name"].lower() in equipped_names,
                }
            )
        self.db.replace_gear_want_list(want_entries)
        return self.db.get_gear_want_list()

    async def pickup_and_identify_loot(
        self,
        item_name_or_kw: str,
        *,
        mob_name: Optional[str] = None,
        room_key: Optional[str] = None,
        already_in_inventory: bool = False,
        from_corpse: Optional[bool] = None,
    ) -> dict[str, Any]:
        """When safe, pick up loot (trying `get <kw> corpse` first only when the caller confirms a corpse source) and identify it."""
        st = self.db.get_character_state()
        if st.get("in_combat"):
            return {"picked_up": False, "identified": False, "reason": "in_combat"}
        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        if hp_cur is not None and hp_max and int(hp_max) > 0:
            if (float(hp_cur) / float(hp_max)) < 0.55:
                return {"picked_up": False, "identified": False, "reason": "unsafe_low_hp"}
        if not already_in_inventory and not self.can_carry_more():
            return {"picked_up": False, "identified": False, "reason": "carry_limit_reached"}

        kw = self.derive_item_keyword(item_name_or_kw)
        r_key = room_key or st.get("room_key")
        picked = already_in_inventory
        corpse_first = bool(from_corpse)
        if not already_in_inventory:
            if corpse_first:
                try:
                    cres = await self.gate.send(
                        f"get {kw} corpse",
                        cooldown_key=f"equipment:get_corpse:{kw}",
                    )
                    c_joined = "\n".join(strip_ansi(l).strip() for l in (cres.lines or []))
                    corpse_missing_err = any(
                        p in c_joined.lower()
                        for p in (
                            "not here",
                            "don't see",
                            "do not see",
                            "no corpse",
                            "nothing like that",
                            "can't find",
                            "cannot find",
                            "isn't in",
                            "not in",
                        )
                    )
                    picked = (
                        cres.outcome == "ok"
                        and not corpse_missing_err
                        and bool(PICKUP_CONFIRM_RE.search(c_joined))
                    )
                except FailedActionError:
                    picked = False
            if not picked:
                try:
                    gres = await self.gate.send(f"get {kw}", cooldown_key=f"equipment:get:{kw}")
                    g_joined = "\n".join(strip_ansi(l).strip() for l in (gres.lines or []))
                    picked = (
                        gres.outcome == "ok"
                        and bool(PICKUP_CONFIRM_RE.search(g_joined))
                    )
                except FailedActionError as exc:
                    return {"picked_up": False, "identified": False, "reason": str(exc)}
            if not picked:
                return {"picked_up": False, "identified": False, "reason": "get_failed"}

        id_res = await self.identify_item(kw, item_name_hint=item_name_or_kw)
        item_key = id_res.get("item_key")
        if item_key:
            self.db.record_item_origin(item_key, origin_mob=mob_name, origin_room_key=r_key)
        if mob_name:
            self.db.record_mob_drop(mob_name, item_name_or_kw)
        return {
            "picked_up": picked,
            "keyword": kw,
            "origin_mob": mob_name,
            "origin_room_key": r_key,
            **id_res,
        }

    def evaluate_gear_run(
        self,
        *,
        bosses: Optional[Any] = None,
        min_upgrade_value: float = 15.0,
        respect_phase: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Select highest-value gear upgrade target ONLY when risk, phase, and item data gate are acceptable."""
        if self._is_phase_gating_active(respect_phase) and self.catalogue is not None:
            phase = self.catalogue.get_bracket_phase()
            if phase == "learning":
                self._record_data_gate_skip("gear_run", "skipped: catalogue phase is learning")
                return None

        if not self.has_sufficient_item_data():
            self._record_data_gate_skip("gear_run")
            return None

        wishlist = self.build_gear_wishlist(respect_phase=respect_phase)
        if not wishlist:
            return None

        st = self.db.get_character_state()
        char_lvl = int(st.get("level") or 1)

        for cand in wishlist:
            if float(cand.get("upgrade_value") or 0.0) < float(min_upgrade_value):
                continue
            src_type = cand.get("source_type")
            src_name = cand.get("source_name") or ""

            if src_type == "shop":
                return {**cand, "risk_acceptable": True, "risk_reason": "safe_shop"}

            if src_type == "mob_drop" and src_name:
                if bosses is not None:
                    danger = bosses.compute_mob_danger(src_name, area=cand.get("area"), room_key=cand.get("room_key"))
                    if danger.far_stronger or danger.is_boss_or_hard:
                        rd = bosses.check_readiness(src_name, target_room_key=cand.get("room_key"))
                        if not rd["ready"]:
                            continue
                else:
                    mob_row = self.db.conn.execute(
                        "SELECT mob_level, consider_text FROM mobs WHERE LOWER(name) = LOWER(?)",
                        (src_name,),
                    ).fetchone()
                    if mob_row:
                        if mob_row["mob_level"] and int(mob_row["mob_level"]) >= char_lvl + 8:
                            continue
                        ct = (mob_row["consider_text"] or "").lower()
                        if any(w in ct for w in ("kill you", "much tougher", "lot tougher", "mad")):
                            continue
                return {**cand, "risk_acceptable": True, "risk_reason": "acceptable_mob_risk"}

            if src_type == "quest":
                cq = self.db.get_quest_catalog_entry(src_name) if src_name else None
                if cq:
                    if not int(cq.get("puzzle_solvable", 1)) or int(cq.get("needs_review") or 0) == 1:
                        continue
                    sug_lvl = self._parse_catalog_suggested_level(cq.get("suggested_level"))
                    if sug_lvl is not None and sug_lvl > char_lvl:
                        continue
                diff_low = str(cand.get("difficulty") or "").lower()
                if any(w in diff_low for w in ("deadly", "impossible", "extreme")):
                    continue
                return {**cand, "risk_acceptable": True, "risk_reason": "acceptable_quest_risk"}

        return None

    # ------------------------------------------------------------------
    # 6. Verified Starter Chest (#1731) & Hilorex's Smithy / Gurg (#1732)
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_wear_restriction_reason(lines: list[str]) -> Optional[str]:
        joined = "\n".join(strip_ansi(l).strip() for l in lines if strip_ansi(l).strip())
        low = joined.lower()
        if not low:
            return None
        patterns = (
            ("class", r"\b(?:your class|cannot wear|can't wear|cannot wield|can't wield|cannot hold|cannot use|only usable by|not for your class)\b"),
            ("level", r"\byou must be level \d+ to use\b"),
            ("layer_conflict", r"\bwon't fit overtop\b"),
            ("size", r"\b(?:not the right size|too small|too large|wrong size|doesn't fit|does not fit)\b"),
            ("alignment", r"\b(?:wrong alignment|anti[-_ ]?good|anti[-_ ]?evil|anti[-_ ]?neutral|your alignment|zapped)\b"),
        )
        for kind, pat in patterns:
            if re.search(pat, low):
                return f"{kind}:{joined[:140]}"
        return None

    @staticmethod
    def is_gurg_greeting_line(line: str) -> bool:
        low = strip_ansi(line).strip().lower()
        return (
            "looks up from his work momentarily" in low
            or "only take what need" in low
            or "a huge cyclopean blacksmith is here" in low
        )

    async def run_starter_chest_step(
        self,
        *,
        container_keyword: str = "chest",
    ) -> dict[str, Any]:
        """In room #1731, look in chest, take ONE of each item (max 3 kw attempts), wear/wield, verify equipment."""
        st = self.db.get_character_state()
        cls = (st.get("class_name") or "unknown").strip().lower()

        try:
            lres = await self.gate.send(
                f"look in {container_keyword}",
                cooldown_key=f"equipment:chest:look:{container_keyword.lower()}",
            )
        except FailedActionError as exc:
            return {"ok": False, "reason": str(exc), "items_taken": [], "items_equipped": {}, "restricted": []}

        if lres.outcome != "ok":
            return {
                "ok": False,
                "reason": lres.failure_reason or lres.outcome,
                "items_taken": [],
                "items_equipped": {},
                "restricted": [],
            }

        look_joined_low = "\n".join(strip_ansi(l) for l in (lres.lines or [])).lower()
        if "is closed" in look_joined_low or "it's closed" in look_joined_low:
            try:
                await self.gate.send(
                    f"open {container_keyword}",
                    cooldown_key=f"equipment:chest:open:{container_keyword.lower()}",
                    respect_cooldown=False,
                )
                lres2 = await self.gate.send(
                    f"look in {container_keyword}",
                    cooldown_key=f"equipment:chest:look_after_open:{container_keyword.lower()}",
                    respect_cooldown=False,
                )
                if lres2.outcome == "ok" and lres2.lines:
                    lres = lres2
            except FailedActionError:
                pass

        parsed = parse_container_contents(lres.lines)
        items_listed = parsed.get("items") or []
        if items_listed:
            self.db.set_kv("starter_chest_empty_verified", False)
        elif "it contains" in "\n".join(strip_ansi(l) for l in (lres.lines or [])).lower() or "nothing" in "\n".join(strip_ansi(l) for l in (lres.lines or [])).lower():
            self.db.set_kv("starter_chest_empty_verified", True)
        taken: list[dict[str, Any]] = []
        restricted: list[dict[str, Any]] = []
        recorded_keys: list[str] = []

        for entry in items_listed:
            item_name = str(entry["name"]).strip()
            cands = self.derive_keyword_candidates(item_name, max_candidates=3)
            kw_csv = ",".join(cands)
            item_key = self.db.upsert_item(
                name=item_name,
                keywords=kw_csv,
                source="newbie chest",
                increment_seen=True,
            )
            recorded_keys.append(item_key)
            if not self.is_identify_capable():
                self.db.enqueue_identify_item(
                    item_key, item_name, cands[0], source="newbie chest"
                )

            if self.db.is_item_restricted_for_class(item_name, cls):
                restricted.append({"item_name": item_name, "reason": "cached_item_restriction"})
                continue

            failed_kws: set[str] = set()
            got_kw: Optional[str] = None
            ctx_key = f"equipment:{st.get('room_area') or 'Academy'}:{st.get('room_key') or 'chest'}:{(st.get('class_name') or 'unknown').lower()}:L{int(st.get('level') or 1)}"
            ordered_cands: list[str] = []
            avoided_cands: list[str] = []
            for kw in cands[:3]:
                lesson = self.db.get_lesson(ctx_key, f"kw:{item_name.lower()}:{kw}")
                if (
                    lesson
                    and int(lesson.get("fail_count") or 0) >= 3
                    and int(lesson.get("success_count") or 0) == 0
                ):
                    avoided_cands.append(kw)
                else:
                    ordered_cands.append(kw)
            # Only fall back to avoided keyword if every single form was avoided
            kw_sequence = ordered_cands if ordered_cands else avoided_cands

            for kw in kw_sequence:
                if kw in failed_kws:
                    continue
                try:
                    gres = await self.gate.send(
                        f"get {kw} {container_keyword}",
                        cooldown_key=f"equipment:chest:get:{kw}",
                        respect_cooldown=False,
                    )
                except FailedActionError:
                    failed_kws.add(kw)
                    self.db.record_lesson_outcome(
                        context_key=ctx_key,
                        action=f"kw:{item_name.lower()}:{kw}",
                        outcome="gate_failed",
                        success=False,
                    )
                    continue

                plain_lines = [strip_ansi(l).strip() for l in gres.lines if strip_ansi(l).strip()]
                joined_low = " ".join(plain_lines).lower()
                if "you do not see" in joined_low or "you don't see" in joined_low or gres.outcome != "ok":
                    failed_kws.add(kw)
                    self.db.record_lesson_outcome(
                        context_key=ctx_key,
                        action=f"kw:{item_name.lower()}:{kw}",
                        outcome="missing_keyword",
                        success=False,
                    )
                    continue
                # A generic SMAUG "Ok." is not proof that the chest transferred
                # this item. Require an explicit pickup line naming the requested
                # keyword; otherwise leave it unacquired rather than wearing or
                # recording an item that may still be inside the container.
                pickup_confirmed = bool(PICKUP_CONFIRM_RE.search("\\n".join(plain_lines))) and (
                    kw.lower() in joined_low
                )
                if pickup_confirmed:
                    got_kw = kw
                    self.db.record_lesson_outcome(
                        context_key=ctx_key,
                        action=f"kw:{item_name.lower()}:{kw}",
                        outcome="acquired",
                        success=True,
                    )
                    break
                failed_kws.add(kw)
                self.db.record_lesson_outcome(
                    context_key=ctx_key,
                    action=f"kw:{item_name.lower()}:{kw}",
                    outcome="unconfirmed_pickup",
                    success=False,
                )
                # Do not try alternate keywords after an ambiguous success-shaped
                # response: the first get may already have transferred one copy.
                break

            if not got_kw:
                continue

            taken.append({"item_name": item_name, "keyword": got_kw, "item_key": item_key})

            # Attempt to wear/wield immediately; never retry if refused by class/size/alignment
            wear_cmd = f"wear {got_kw}"
            try:
                wres = await self.gate.send(
                    wear_cmd,
                    cooldown_key=f"equipment:chest:wear:{got_kw}",
                    respect_cooldown=False,
                )
            except FailedActionError as exc:
                refusal_msg = self._extract_wear_restriction_reason([str(exc)])
                if refusal_msg:
                    self.db.record_item_restriction(
                        item_name, cls, refusal_msg, item_key=item_key, raw_line=str(exc)
                    )
                    restricted.append({"item_name": item_name, "reason": refusal_msg})
                continue

            plain_w = [strip_ansi(l).strip() for l in wres.lines if strip_ansi(l).strip()]
            refusal = self._extract_wear_restriction_reason(plain_w)
            if refusal:
                self.db.record_item_restriction(
                    item_name,
                    cls,
                    refusal,
                    item_key=item_key,
                    raw_line="\n".join(plain_w),
                )
                restricted.append({"item_name": item_name, "reason": refusal})
                continue

            if wres.outcome != "ok":
                # Could be wieldable weapon rather than wearable armor
                try:
                    wlres = await self.gate.send(
                        f"wield {got_kw}",
                        cooldown_key=f"equipment:chest:wield:{got_kw}",
                        respect_cooldown=False,
                    )
                    plain_wl = [strip_ansi(l).strip() for l in wlres.lines if strip_ansi(l).strip()]
                    ref_wl = self._extract_wear_restriction_reason(plain_wl)
                    if ref_wl:
                        self.db.record_item_restriction(
                            item_name,
                            cls,
                            ref_wl,
                            item_key=item_key,
                            raw_line="\n".join(plain_wl),
                        )
                        restricted.append({"item_name": item_name, "reason": ref_wl})
                except FailedActionError:
                    pass

        equipped_map: dict[str, str] = {}
        try:
            eqres = await self.gate.send("equipment", cooldown_key="equipment:chest:verify")
            if eqres.outcome == "ok" and eqres.lines:
                equipped_map = self.parse_equipment_output(eqres.lines)
                for slot, eq_name in equipped_map.items():
                    eq_low = eq_name.lower()
                    for entry in items_listed:
                        inm = str(entry["name"]).strip()
                        if inm.lower() in eq_low or eq_low in inm.lower():
                            self.db.upsert_item(
                                name=inm,
                                keywords=",".join(self.derive_keyword_candidates(inm, max_candidates=3)),
                                wear_location=slot,
                                source="newbie chest",
                                increment_seen=False,
                            )
        except FailedActionError:
            pass

        return {
            "ok": True,
            "listed_count": len(items_listed),
            "recorded_keys": recorded_keys,
            "items_taken": taken,
            "items_equipped": equipped_map,
            "restricted": restricted,
        }

    async def run_starter_smithy_step(
        self,
        *,
        incoming_lines: Optional[list[str]] = None,
        clock: Optional[Callable[[], float]] = None,
        cooldown_sec: float = 30.0,
    ) -> dict[str, Any]:
        """In room #1732 (Hilorex's Smithy), ignore Gurg's arrival greeting, ask once (>=30s cooldown), wield & record weapon."""
        now_fn = clock or self._clock
        now = float(now_fn())
        last_ts = self._last_smithy_request_ts
        if last_ts is None:
            kv_ts = self.db.get_kv("last_smithy_request_ts")
            if isinstance(kv_ts, (int, float)):
                last_ts = float(kv_ts)

        if last_ts is not None and (now - last_ts) < float(cooldown_sec):
            return {
                "sent": False,
                "reason": "smithy_cooldown_active",
                "remaining_sec": round(float(cooldown_sec) - (now - last_ts), 2),
            }

        # Ignore Gurg arrival greeting lines; never treat them as a reply or re-trigger
        _ = [l for l in (incoming_lines or []) if not self.is_gurg_greeting_line(l)]

        from collections import Counter
        from dod_bot_pkg.hunting import parse_npc_instruction_line

        st = self.db.get_character_state()
        # Capture baseline inventory before talking to Gurg
        before_counts: Counter[str] = Counter()
        try:
            ires0 = await self.gate.send(
                "inventory",
                cooldown_key="equipment:smithy:inv_before",
                respect_cooldown=False,
            )
            if ires0.outcome == "ok" and ires0.lines:
                before_counts = Counter(it["name"] for it in self.parse_inventory_output(ires0.lines).items)
        except FailedActionError:
            pass

        self._last_smithy_request_ts = now
        self.db.set_kv("last_smithy_request_ts", now)

        try:
            sres = await self.gate.send(
                "say I need a weapon",
                cooldown_key="equipment:smithy:request",
                respect_cooldown=False,
            )
        except FailedActionError as exc:
            return {"sent": True, "wielded": False, "reason": str(exc)}

        reply_lines = [
            strip_ansi(l).strip()
            for l in (sres.lines or [])
            if strip_ansi(l).strip() and not self.is_gurg_greeting_line(l)
        ]

        # Check inventory delta right after asking
        inv_items: list[dict[str, str]] = []
        gained_name: Optional[str] = None
        try:
            ires = await self.gate.send(
                "inventory",
                cooldown_key="equipment:smithy:inventory",
                respect_cooldown=False,
            )
            if ires.outcome == "ok":
                inv_items = self.parse_inventory_output(ires.lines).items
                delta = Counter(it["name"] for it in inv_items) - before_counts
                if delta:
                    gained_name = next(iter(delta.elements()))
        except FailedActionError:
            pass

        # If no weapon yet, check Gurg's reply for a quoted / "say <phrase>" instruction & execute once
        if gained_name is None:
            followup_info: Optional[dict[str, str]] = None
            for rl in reply_lines:
                cand_info = parse_npc_instruction_line(rl, context="starter_flow")
                if cand_info and cand_info["phrase"].lower() != "i need a weapon":
                    followup_info = cand_info
                    break
            if followup_info is None and reply_lines:
                cand_info = parse_npc_instruction_line("\n".join(reply_lines), context="starter_flow")
                if cand_info and cand_info["phrase"].lower() != "i need a weapon":
                    followup_info = cand_info
            if followup_info is not None:
                phrase = followup_info["phrase"]
                npc_name = "Gurg" if followup_info["npc"] == "unknown" else followup_info["npc"]
                self.db.upsert_npc_instruction(
                    npc=npc_name,
                    text=followup_info["text"],
                    phrase=phrase,
                    context="starter_flow",
                    used=True,
                    outcome="sent",
                )
                try:
                    fres = await self.gate.send(
                        f"say {phrase}",
                        cooldown_key="equipment:smithy:followup",
                        respect_cooldown=False,
                    )
                    reply_lines.extend(
                        strip_ansi(l).strip()
                        for l in (fres.lines or [])
                        if strip_ansi(l).strip() and not self.is_gurg_greeting_line(l)
                    )
                except FailedActionError:
                    pass
                try:
                    ires2 = await self.gate.send(
                        "inventory",
                        cooldown_key="equipment:smithy:inventory_after_followup",
                        respect_cooldown=False,
                    )
                    if ires2.outcome == "ok":
                        inv_items = self.parse_inventory_output(ires2.lines).items
                        delta2 = Counter(it["name"] for it in inv_items) - before_counts
                        if delta2:
                            gained_name = next(iter(delta2.elements()))
                            self.db.mark_npc_instruction_outcome(
                                npc=npc_name,
                                phrase=phrase,
                                context="starter_flow",
                                used=True,
                                outcome="weapon_granted",
                            )
                except FailedActionError:
                    pass

        weapon_hints = (
            "sword", "dagger", "mace", "axe", "staff", "wand", "spear",
            "club", "hammer", "flail", "blade", "dirk", "knuckle", "bow", "weapon",
        )
        weapon_cand: Optional[dict[str, str]] = (
            {"name": gained_name, "keyword": self.derive_item_keyword(gained_name)}
            if gained_name
            else None
        )
        if weapon_cand is None:
            for it in inv_items:
                low = it["name"].lower()
                if any(re.search(rf"\b{w}\b", low) for w in weapon_hints):
                    weapon_cand = it
                    break
        if weapon_cand is None and inv_items:
            for rl in reply_lines:
                m_g = re.search(r"(?:gives you|hands you|forges you)\s+(.+?)\.?$", rl, re.IGNORECASE)
                if m_g:
                    w_name = m_g.group(1).strip()
                    weapon_cand = {"name": w_name, "keyword": self.derive_item_keyword(w_name)}
                    break

        wielded = False
        item_key: Optional[str] = None
        if weapon_cand is not None:
            w_name = weapon_cand["name"]
            for kw in self.derive_keyword_candidates(w_name, max_candidates=3):
                try:
                    wres = await self.gate.send(
                        f"wield {kw}",
                        cooldown_key=f"equipment:smithy:wield:{kw}",
                        respect_cooldown=False,
                    )
                    if wres.outcome == "ok":
                        wielded = True
                        break
                except FailedActionError:
                    continue
            item_key = self.db.upsert_item(
                name=w_name,
                keywords=",".join(self.derive_keyword_candidates(w_name, max_candidates=3)),
                item_type="weapon",
                wear_location="wield",
                source="Gurg",
                increment_seen=True,
            )
            if wielded:
                self.db.upsert_equipped_gear(
                    slot="wield",
                    item_key=item_key,
                    item_name=w_name,
                    keyword=self.derive_item_keyword(w_name),
                    score=1.0,
                )
            w_type = next((wt for wt in self.WEAPON_TYPES if re.search(rf"\b{wt}\b", w_name.lower())), None)
            self.db.record_starter_weapon(
                char_name=st.get("char_name"),
                class_name=str(st.get("class_name") or "Unknown"),
                weapon_name=w_name,
                weapon_type=w_type,
                reply_text="\n".join(reply_lines),
            )

        return {
            "sent": True,
            "reply_lines": reply_lines,
            "weapon": weapon_cand["name"] if weapon_cand else None,
            "wielded": wielded,
            "item_key": item_key,
        }

    # ------------------------------------------------------------------
    # 7. Pre-ID Rules (Seeded/Starter Only), Corpse All-Loot & Best Known Loadout
    # ------------------------------------------------------------------
    STARTER_SEEDED_SOURCES = ("newbie chest", "gurg", "orc thief", "gorstal")
    WEAPON_TYPES = ("whip", "sword", "dagger", "mace", "axe", "spear", "flail", "staff", "bow", "polearm", "club", "hammer", "dirk", "blade")

    def _is_starter_or_seeded_item(self, item: dict[str, Any]) -> bool:
        src = str(item.get("source") or "").lower()
        orig_mob = str(item.get("origin_mob") or "").lower()
        name = str(item.get("name") or "").lower()
        if any(s in src for s in self.STARTER_SEEDED_SOURCES):
            return True
        if any(s in orig_mob for s in ("orc thief", "gorstal", "gurg")):
            return True
        for s in self.db.get_gear_sources():
            if str(s.get("item_name") or "").lower() == name and int(s.get("seeded") or 0) == 1:
                return True
        return False

    def _infer_weapon_type(self, item: dict[str, Any], text_blob: str = "") -> Optional[str]:
        hay = f"{item.get('name') or ''} {item.get('item_type') or ''} {text_blob}".lower()
        for wt in self.WEAPON_TYPES:
            if re.search(rf"\b{wt}\b", hay):
                return wt
        return None

    def can_wear_before_identify(
        self,
        item: dict[str, Any],
        *,
        examine_lines: Optional[list[str]] = None,
        compare_lines: Optional[list[str]] = None,
        help_body: Optional[str] = None,
    ) -> tuple[bool, str]:
        """Allow pre-ID wear ONLY from starter/seeded sources after examine/compare + weapon skill check."""
        name = str(item.get("name") or "unknown")
        item_key = item.get("item_key")

        if self.is_item_identified(item):
            ok_r, why_r = self.check_item_restrictions(item)
            return ok_r, why_r or "identified_usable"

        if not self._is_starter_or_seeded_item(item):
            if item_key:
                self.db.enqueue_identify_item(
                    item_key, name, self.derive_item_keyword(name), source=str(item.get("source") or "unidentified")
                )
            return False, "unidentified_non_seeded_source"

        inspected_text = "\n".join(
            [strip_ansi(l) for l in (examine_lines or [])]
            + [strip_ansi(l) for l in (compare_lines or [])]
            + ([str(item.get("raw_identify_text") or "")] if item.get("raw_identify_text") else [])
        ).strip()
        if not inspected_text:
            return False, "examine_or_compare_required"

        low = inspected_text.lower()
        if re.search(r"\b(cursed|curse|nodrop|no[-_ ]drop|noremove|no[-_ ]remove|locked)\b", low):
            if item_key:
                self.db.flag_item_needs_review(item_key, "pre_id_cursed_or_locked")
            return False, "pre_id_cursed_or_locked"

        refusal = self._extract_wear_restriction_reason([inspected_text])
        if refusal:
            return False, f"pre_id_restricted:{refusal}"

        # Check restrictions via examine/compare text
        temp_item = dict(item)
        temp_item["raw_identify_text"] = inspected_text
        ok_r, why_r = self.check_item_restrictions(temp_item)
        if not ok_r:
            return False, str(why_r)

        # Confirm slot compatibility via examine/compare or stored wear_location
        slot = normalize_wear_slot(item.get("wear_location"), item.get("item_type"))
        if not slot:
            for slot_k, canon in EQUIP_SLOT_CANON.items():
                if re.search(rf"\b{re.escape(slot_k)}\b", low):
                    slot = canon
                    break
            if not slot:
                if any(w in low or w in name.lower() for w in ("ring",)):
                    slot = "finger"
                elif any(w in low or w in name.lower() for w in ("helmet", "helm", "visor", "basinet", "cap")):
                    slot = "head"
                elif any(w in low or w in name.lower() for w in ("buckler", "shield")):
                    slot = "shield"
                elif self._infer_weapon_type(item, low):
                    slot = "wield"
        if not slot:
            return False, "slot_unconfirmed"

        # Weapons require class usability + help-verified matching weapon skill
        w_type = self._infer_weapon_type(item, low)
        if slot == "wield" or w_type is not None:
            st = self.db.get_character_state()
            cls = (st.get("class_name") or "").strip().lower()
            w_type_eff = w_type or "weapon"
            h_txt = (
                help_body
                or self.db.get_help_topic_body(w_type_eff)
                or self.db.get_help_topic_body(f"{w_type_eff}s")
                or self.db.get_help_topic_body("weapons")
                or self.db.get_help_topic_body(cls)
                or ""
            ).lower()
            if not h_txt:
                return False, f"weapon_skill_help_missing:{w_type_eff}"
            if cls and re.search(rf"\b{re.escape(cls)}s?\s+(?:cannot|can't|may not)\s+(?:wield|use)\s+{re.escape(w_type_eff)}", h_txt):
                return False, f"weapon_skill_class_blocked:{cls}:{w_type_eff}"
            # Verify help mentions the weapon skill OR character has matching skill recorded
            has_skill_row = bool(cls and self.db.character_has_skill(cls, w_type_eff))
            help_mentions_skill = (w_type_eff in h_txt) or (f"{w_type_eff}s" in h_txt)
            if not (has_skill_row or help_mentions_skill):
                return False, f"weapon_skill_unverified:{w_type_eff}"
            if cls and any(w in h_txt for w in ("only", "usable by", "classes:", "restricted to")):
                if cls not in h_txt and not has_skill_row:
                    return False, f"weapon_skill_not_for_class:{cls}:{w_type_eff}"

        return True, f"seeded_pre_id_ok:{slot}"

    async def loot_corpse_all(
        self,
        mob_name: Optional[str] = None,
        *,
        corpse_keyword: str = "corpse",
        room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Loot corpse via `get all corpse`, keep keys in `item_keep`, and obey ID/pre-ID rules."""
        st = self.db.get_character_state()
        r_key = room_key or st.get("room_key")
        try:
            res = await self.gate.send(
                f"get all {corpse_keyword}",
                cooldown_key=f"equipment:get_all:{corpse_keyword.lower()}",
                respect_cooldown=False,
            )
        except FailedActionError as exc:
            return {"ok": False, "reason": str(exc), "kept_keys": [], "looted": [], "equipped": [], "queued": []}

        lines = res.lines or []
        if self.catalogue is not None:
            self.catalogue.process_game_lines(lines, room_key=r_key)

        from dod_bot_pkg.parser import strip_item_flags

        looted: list[str] = []
        kept_keys: list[str] = []
        equipped: list[str] = []
        queued: list[str] = []
        seen_names: set[str] = set()

        for raw in lines:
            clean = strip_ansi(raw).strip()
            m = re.match(r"^You get\s+(.+?)\s+from\s+.+?\.?$", clean, re.IGNORECASE)
            if not m:
                continue
            raw_item = m.group(1).strip()
            clean_name, flags = strip_item_flags(raw_item)
            if not clean_name or any(c in clean_name.lower() for c in ("gold coin", "silver coin", "copper coin", "coins")):
                continue
            if clean_name.lower() in seen_names:
                continue
            seen_names.add(clean_name.lower())
            looted.append(clean_name)

            kw = self.derive_item_keyword(clean_name)
            item_key = (
                self.catalogue.log_item_encounter(
                    raw_item,
                    source="corpse",
                    special_properties=" ".join(f.lower() for f in flags) if flags else None,
                    origin_mob=mob_name,
                    origin_room_key=r_key,
                    enqueue_identify=True,
                )
                if self.catalogue is not None
                else self.db.upsert_item(
                    name=clean_name,
                    keywords=kw,
                    source="corpse",
                    origin_mob=mob_name,
                    origin_room_key=r_key,
                    increment_seen=True,
                )
            )
            if mob_name:
                self.db.record_mob_drop(mob_name, clean_name)
                self.db.verify_gear_source(mob_name, clean_name, room_key=r_key)

            if re.search(r"\bkey\b", clean_name, re.IGNORECASE):
                self.db.add_keep_item(clean_name, item_key=item_key, reason="key", keyword=kw)
                kept_keys.append(clean_name)
                continue

            item_full = self.db.get_item_with_stats(item_key)
            if not item_full:
                continue

            if self.is_identify_capable():
                id_res = await self.identify_item(kw, item_name_hint=clean_name)
                if id_res.get("identified"):
                    eq_res = await self.equip_if_upgrade(kw, id_res.get("item_key") or item_key)
                    if eq_res.get("equipped"):
                        equipped.append(clean_name)
                else:
                    queued.append(clean_name)
            elif self._is_starter_or_seeded_item(item_full):
                ex_lines: list[str] = []
                cmp_lines: list[str] = []
                for cmd, dest in ((f"examine {kw}", ex_lines), (f"compare {kw}", cmp_lines)):
                    try:
                        ir = await self.gate.send(cmd, cooldown_key=f"equipment:preid:{cmd}", respect_cooldown=False)
                        if ir.outcome == "ok" and ir.lines:
                            dest.extend(ir.lines)
                    except FailedActionError:
                        pass
                ok_pre, _ = self.can_wear_before_identify(
                    item_full, examine_lines=ex_lines, compare_lines=cmp_lines
                )
                if ok_pre:
                    slot = normalize_wear_slot(item_full.get("wear_location"), item_full.get("item_type"))
                    if not slot and self._infer_weapon_type(item_full):
                        slot = "wield"
                    cmd = self._equip_command_for_slot(slot or "wear", kw)
                    try:
                        wres = await self.gate.send(cmd, cooldown_key=f"equipment:preid_wear:{kw}", respect_cooldown=False)
                        if wres.outcome == "ok" and not self._extract_wear_restriction_reason(wres.lines or []):
                            equipped.append(clean_name)
                    except FailedActionError:
                        pass
                else:
                    self.db.enqueue_identify_item(item_key, clean_name, kw, source=f"corpse:{mob_name or 'unknown'}")
                    queued.append(clean_name)
            else:
                self.db.enqueue_identify_item(item_key, clean_name, kw, source=f"corpse:{mob_name or 'unknown'}")
                queued.append(clean_name)

        return {
            "ok": res.outcome == "ok",
            "looted": looted,
            "kept_keys": kept_keys,
            "equipped": equipped,
            "queued": queued,
        }

    @staticmethod
    def format_nth_keyword(keyword: str, index: int = 1) -> str:
        """Format disambiguated MUD target keyword (`N.keyword` for index >= 2)."""
        base = re.sub(r"^\d+\.", "", str(keyword or "").strip())
        if not base:
            return ""
        return f"{int(index)}.{base}" if int(index) > 1 else base

    def find_duplicate_keyword_targets(
        self,
        items: list[dict[str, Any]] | list[str],
    ) -> list[dict[str, Any]]:
        """Assign sequential `N.keyword` targets across a list of carried/container items."""
        counts: dict[str, int] = {}
        out: list[dict[str, Any]] = []
        for entry in items:
            if isinstance(entry, dict):
                name = str(entry.get("name") or "").strip()
                kw = str(entry.get("keyword") or self.derive_item_keyword(name)).strip().lower()
            else:
                name = str(entry or "").strip()
                kw = self.derive_item_keyword(name).strip().lower()
            if not name or not kw:
                continue
            idx = counts.get(kw, 0) + 1
            counts[kw] = idx
            out.append(
                {
                    "name": name,
                    "base_keyword": kw,
                    "index": idx,
                    "target": self.format_nth_keyword(kw, idx),
                }
            )
        return out

    async def loot_corpse_multipass(
        self,
        mob_name: Optional[str] = None,
        *,
        corpse_keyword: str = "corpse",
        room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Prioritize keys, consumables, and valuable gear when carry capacity is tight."""
        if self.can_carry_more(additional_items=3):
            res = await self.loot_corpse_all(
                mob_name=mob_name,
                corpse_keyword=corpse_keyword,
                room_key=room_key,
            )
            res["mode"] = "full_loot"
            res["skipped_full"] = []
            return res

        st = self.db.get_character_state()
        r_key = room_key or st.get("room_key")
        # Always loot coins first (takes 0 carry slots)
        try:
            await self.gate.send(
                f"get coins {corpse_keyword}",
                cooldown_key=f"equipment:get_coins:{corpse_keyword.lower()}",
                respect_cooldown=False,
            )
        except FailedActionError:
            pass

        try:
            ex_res = await self.gate.send(
                f"examine {corpse_keyword}",
                cooldown_key=f"equipment:examine:{corpse_keyword.lower()}",
                respect_cooldown=False,
            )
        except FailedActionError as exc:
            return {"ok": False, "mode": "multipass", "reason": str(exc), "looted": [], "skipped_full": [], "kept_keys": []}

        corpse_parsed = parse_corpse_contents(ex_res.lines or [])
        cont_parsed = parse_container_contents(ex_res.lines or [])
        if corpse_parsed.get("items"):
            raw_items = [str(e.get("name") or "").strip() for e in corpse_parsed["items"]]
        elif cont_parsed.get("items"):
            raw_items = [
                str(e.get("name") or "").strip() if isinstance(e, dict) else str(e).strip()
                for e in cont_parsed["items"]
            ]
        elif cont_parsed.get("container") and cont_parsed.get("unknown"):
            raw_items = [str(u).strip() for u in cont_parsed["unknown"] if str(u).strip()]
        else:
            raw_items = []
        numbered = self.find_duplicate_keyword_targets([n for n in raw_items if n and "coin" not in n.lower()])

        def _priority_key(it: dict[str, Any]) -> tuple[int, str]:
            nm = it["name"].lower()
            if re.search(r"\bkey\b", nm) or self.db.is_item_kept(it["name"]):
                return (0, nm)
            if any(w in nm for w in ("scroll", "potion", "pill", "wand", "staff", "bread", "ration", "waterskin", "bag", "backpack", "sack")):
                return (1, nm)
            matches = self.db.find_items_by_name_or_keyword(it["name"])
            if any(normalize_wear_slot(m.get("wear_location"), m.get("item_type")) for m in matches):
                return (2, nm)
            return (3, nm)

        numbered.sort(key=_priority_key)
        looted: list[str] = []
        skipped_full: list[str] = []
        kept_keys: list[str] = []
        equipped: list[str] = []
        queued: list[str] = []
        # Process highest-priority targets sequentially until carry limit or done
        for entry in numbered:
            if hasattr(self.gate, "is_stopped") and self.gate.is_stopped():
                break
            if not self.can_carry_more(additional_items=1):
                skipped_full.append(entry["name"])
                continue
            target_kw = entry["target"]
            try:
                gres = await self.gate.send(
                    f"get {target_kw} {corpse_keyword}",
                    cooldown_key=f"equipment:get_multipass:{corpse_keyword.lower()}:{target_kw}",
                    respect_cooldown=False,
                )
            except FailedActionError:
                skipped_full.append(entry["name"])
                continue
            g_joined = "\n".join(strip_ansi(l) for l in (gres.lines or [])).lower()
            if gres.outcome != "ok" or any(h in g_joined for h in ("can't carry", "cannot carry", "too heavy", "more items")):
                skipped_full.append(entry["name"])
                continue

            looted.append(entry["name"])
            cur_cnt = int(self.db.get_character_state().get("inventory_count") or 0)
            self.db.update_character_vitals(inventory_count=cur_cnt + 1)

            kw = entry["base_keyword"]
            item_key = self.db.upsert_item(
                name=entry["name"],
                keywords=kw,
                source="corpse",
                origin_mob=mob_name,
                origin_room_key=r_key,
                increment_seen=True,
            )
            if re.search(r"\bkey\b", entry["name"], re.IGNORECASE):
                self.db.add_keep_item(entry["name"], item_key=item_key, reason="key", keyword=kw)
                kept_keys.append(entry["name"])
            else:
                self.db.enqueue_identify_item(item_key, entry["name"], kw, source=f"corpse:{mob_name or 'unknown'}")
                queued.append(entry["name"])

        return {
            "ok": True,
            "mode": "multipass",
            "looted": looted,
            "skipped_full": skipped_full,
            "kept_keys": kept_keys,
            "equipped": equipped,
            "queued": queued,
        }

    def plan_lost_corpse_regear(
        self,
        player_state: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Build a prioritized re-gear plan (bags/inv -> stored/vault -> shops) when corpse gear is lost."""
        st = player_state or self.db.get_character_state()
        cov = self.assess_gear_coverage(st)
        equipped_slots = {str(g.get("slot") or "").lower() for g in self.db.get_equipped_gear()}
        critical_slots = ("wield", "body", "head", "legs", "feet", "hands", "arms", "shield", "light")
        missing_slots = [s for s in critical_slots if s not in equipped_slots]
        if not missing_slots and cov.get("gear_satisfied"):
            return {
                "needs_regear": False,
                "missing_slots": [],
                "steps": [],
                "estimated_cost_copper": 0,
            }

        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        align = st.get("alignment")
        eff_copper = max(
            int(st.get("total_copper") or 0),
            int(st.get("gold") or 0) * 100,
        )

        # Build available name lookup from inventory + carried bags + vault
        inv_items = {str(it.get("name") or "").lower(): it for it in self.db.get_inventory_snapshot() if it.get("name")}
        bag_map = self.db.get_kv("carried_bag_contents", {}) or {}
        bag_lookup: dict[str, str] = {}
        if isinstance(bag_map, dict):
            for b_kw, b_data in bag_map.items():
                if not isinstance(b_data, dict):
                    continue
                for bit in b_data.get("items") or []:
                    bn = str(bit.get("name") or "").strip().lower()
                    if bn and bn not in bag_lookup:
                        bag_lookup[bn] = str(b_kw)

        vault_data = self.db.get_kv("vault_contents", {}) or {}
        vault_names: set[str] = set()
        if isinstance(vault_data, dict):
            for vn in vault_data.get("items") or []:
                s = str(vn.get("name") if isinstance(vn, dict) else vn).strip().lower()
                if s:
                    vault_names.add(s)
        elif isinstance(vault_data, list):
            for vn in vault_data:
                s = str(vn.get("name") if isinstance(vn, dict) else vn).strip().lower()
                if s:
                    vault_names.add(s)

        shop_offers_by_name: dict[str, dict[str, Any]] = {}
        for sr in self.db.conn.execute(
            """
            SELECT si.item_name, si.price, si.currency, s.room_key, s.shopkeeper, s.area
            FROM shop_items si
            JOIN shops s ON s.shop_key = si.shop_key
            ORDER BY si.price ASC
            """
        ).fetchall():
            nm = str(sr["item_name"] or "").strip().lower()
            if nm and nm not in shop_offers_by_name:
                shop_offers_by_name[nm] = dict(sr)

        def _best_owned_for_slot(name_iterable: Any, target_slot: str) -> Optional[tuple[Any, dict[str, Any]]]:
            best_ev = None
            best_item = None
            for raw_n in name_iterable:
                for it in self.db.find_items_by_name_or_keyword(raw_n):
                    ev = self.score_item(it, class_name=cls, alignment=align, level=lvl)
                    if ev.identified and ev.usable and ev.slot and ev.slot.lower() == target_slot:
                        if best_ev is None or ev.score > best_ev.score:
                            best_ev = ev
                            best_item = it
            if best_ev is not None and best_item is not None:
                return best_ev, best_item
            return None

        loadout = self.best_known_loadout(class_name=cls, level=lvl, alignment=align)
        steps: list[dict[str, Any]] = []
        est_cost = 0

        for slot in missing_slots:
            cand = loadout.get(slot)
            cand_name = str(cand["name"]).lower() if cand else ""
            owned_inv = _best_owned_for_slot(inv_items.keys(), slot)
            owned_bag = _best_owned_for_slot(bag_lookup.keys(), slot)
            owned_vault = _best_owned_for_slot(vault_names, slot)

            if cand and cand_name in inv_items:
                steps.append({
                    "slot": slot,
                    "source": "inventory",
                    "action": "equip",
                    "item_name": cand["name"],
                    "keyword": cand["keyword"],
                    "item_key": cand["item_key"],
                    "cost_copper": 0,
                })
            elif owned_inv is not None:
                ev_inv, it_inv = owned_inv
                steps.append({
                    "slot": slot,
                    "source": "inventory",
                    "action": "equip",
                    "item_name": ev_inv.name,
                    "keyword": self.derive_item_keyword(ev_inv.name, it_inv.get("keywords")),
                    "item_key": ev_inv.item_key,
                    "cost_copper": 0,
                })
            elif cand and cand_name in bag_lookup:
                steps.append({
                    "slot": slot,
                    "source": "bag",
                    "bag_keyword": bag_lookup[cand_name],
                    "action": "retrieve_and_equip",
                    "item_name": cand["name"],
                    "keyword": cand["keyword"],
                    "item_key": cand["item_key"],
                    "cost_copper": 0,
                })
            elif owned_bag is not None:
                ev_bag, it_bag = owned_bag
                steps.append({
                    "slot": slot,
                    "source": "bag",
                    "bag_keyword": bag_lookup[ev_bag.name.lower()],
                    "action": "retrieve_and_equip",
                    "item_name": ev_bag.name,
                    "keyword": self.derive_item_keyword(ev_bag.name, it_bag.get("keywords")),
                    "item_key": ev_bag.item_key,
                    "cost_copper": 0,
                })
            elif cand and cand_name in vault_names:
                steps.append({
                    "slot": slot,
                    "source": "vault",
                    "action": "withdraw_and_equip",
                    "item_name": cand["name"],
                    "keyword": cand["keyword"],
                    "item_key": cand["item_key"],
                    "cost_copper": 0,
                })
            elif owned_vault is not None:
                ev_vlt, it_vlt = owned_vault
                steps.append({
                    "slot": slot,
                    "source": "vault",
                    "action": "withdraw_and_equip",
                    "item_name": ev_vlt.name,
                    "keyword": self.derive_item_keyword(ev_vlt.name, it_vlt.get("keywords")),
                    "item_key": ev_vlt.item_key,
                    "cost_copper": 0,
                })
            else:
                # Find cheapest affordable shop item matching this missing slot
                best_shop_step: Optional[dict[str, Any]] = None
                for offer_low, offer in shop_offers_by_name.items():
                    matches = self.db.find_items_by_name_or_keyword(offer["item_name"])
                    for it in matches:
                        ev = self.score_item(it, class_name=cls, alignment=align, level=lvl)
                        if not (ev.identified and ev.usable and ev.slot and ev.slot.lower() == slot):
                            continue
                        cur_str = str(offer.get("currency") or "gold").lower()
                        cost_c = normalize_currency_to_copper(int(offer.get("price") or 0), cur_str)
                        if cost_c <= eff_copper - est_cost:
                            best_shop_step = {
                                "slot": slot,
                                "source": "shop",
                                "action": "buy_and_equip",
                                "item_name": ev.name,
                                "keyword": self.derive_item_keyword(ev.name, it.get("keywords")),
                                "item_key": ev.item_key,
                                "room_key": offer.get("room_key"),
                                "shopkeeper": offer.get("shopkeeper"),
                                "cost_copper": cost_c,
                            }
                            break
                    if best_shop_step is not None:
                        break
                if best_shop_step is not None:
                    est_cost += int(best_shop_step["cost_copper"])
                    steps.append(best_shop_step)

        return {
            "needs_regear": bool(missing_slots or not cov.get("gear_satisfied")),
            "missing_slots": missing_slots,
            "steps": steps,
            "estimated_cost_copper": est_cost,
        }

    async def inspect_carried_bags(
        self,
        *,
        inventory_lines: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Inspect carried bags via `look in <bag>` and persist contents in DB KV."""
        if inventory_lines is None:
            try:
                ires = await self.gate.send("inventory", cooldown_key="equipment:inventory_bags")
                inventory_lines = ires.lines if ires.outcome == "ok" else []
            except FailedActionError:
                inventory_lines = []

        snap = self.parse_inventory_output(inventory_lines)
        bags = [it for it in snap.items if self._is_bag_item(it["name"])]
        bag_contents: dict[str, dict[str, Any]] = {}

        for bag in bags:
            b_kw = bag["keyword"]
            cd_key = f"equipment:look_in:{b_kw.lower()}"
            if self.gate.is_on_cooldown(cd_key):
                continue
            try:
                lres = await self.gate.send(f"look in {b_kw}", cooldown_key=cd_key)
            except FailedActionError:
                continue
            if lres.outcome != "ok":
                continue
            parsed = parse_container_contents(lres.lines)
            extracted_names: list[str] = []
            for entry in parsed.get("items") or []:
                ename = str(entry.get("name") or "").strip() if isinstance(entry, dict) else str(entry).strip()
                if ename:
                    extracted_names.append(ename)
            if not extracted_names:
                for uline in parsed.get("unknown") or []:
                    u = strip_ansi(str(uline)).strip()
                    if not u or u.startswith("[") or u.endswith(">") or u.lower() in ("nothing.", "empty."):
                        continue
                    extracted_names.append(u)
            items_parsed = [
                {"name": n, "keyword": self.derive_item_keyword(n)}
                for n in extracted_names
            ]
            bag_contents[b_kw] = {
                "bag_name": bag["name"],
                "bag_keyword": b_kw,
                "items": items_parsed,
            }

        if bags or snap.items or any(strip_ansi(l).strip() for l in inventory_lines):
            self.db.set_kv("carried_bag_contents", bag_contents)
        else:
            existing_bags = self.db.get_kv("carried_bag_contents", {})
            if isinstance(existing_bags, dict) and existing_bags:
                bag_contents = existing_bags
        return {
            "inventory": snap,
            "bags": bags,
            "bag_contents": bag_contents,
        }

    async def retrieve_bag_item(
        self,
        item_keyword: str,
        bag_keyword: str,
    ) -> dict[str, Any]:
        """Retrieve an item from a carried bag via `get <item> <bag>` through CommandGate."""
        kw = item_keyword.strip()
        b_kw = bag_keyword.strip()
        cmd = f"get {kw} {b_kw}"
        cd_key = f"equipment:get_bag:{b_kw.lower()}:{kw.lower()}"
        if self.gate.is_on_cooldown(cd_key):
            return {"retrieved": False, "command": cmd, "reason": "cooldown_active"}
        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"retrieved": False, "command": cmd, "reason": str(exc)}
        joined = "\n".join(strip_ansi(l) for l in res.lines).lower()
        fail_hints = ("not in", "don't see", "nothing like that", "cannot carry", "too heavy", "can't carry")
        if res.outcome != "ok" or any(h in joined for h in fail_hints):
            return {
                "retrieved": False,
                "command": cmd,
                "reason": res.failure_reason or joined.strip() or res.outcome,
                "lines": res.lines,
            }

        bag_map = dict(self.db.get_kv("carried_bag_contents", {}) or {})
        if b_kw in bag_map and isinstance(bag_map[b_kw], dict):
            cur_items = list(bag_map[b_kw].get("items") or [])
            removed_one = False
            kept_items: list[dict[str, Any]] = []
            for entry in cur_items:
                ename = str(entry.get("name") or "").lower()
                ekw = str(entry.get("keyword") or "").lower()
                if not removed_one and (kw.lower() == ekw or kw.lower() in ename):
                    removed_one = True
                    continue
                kept_items.append(entry)
            bag_map[b_kw]["items"] = kept_items
            self.db.set_kv("carried_bag_contents", bag_map)

        return {"retrieved": True, "command": cmd, "bag_keyword": b_kw, "lines": res.lines}

    def best_known_loadout(
        self,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
        alignment: Optional[int] = None,
    ) -> dict[str, dict[str, Any]]:
        """Optimize total equipment set score across hand clusters (2H vs 1H+shield/hold vs dual-wield) and paired slots."""
        st = self.db.get_character_state()
        cls = class_name if class_name is not None else st.get("class_name")
        lvl = level if level is not None else st.get("level")
        align = alignment if alignment is not None else st.get("alignment")

        by_slot: dict[str, list[tuple[float, dict[str, Any], ItemEvaluation]]] = {}
        rows = self.db.conn.execute("SELECT item_key FROM items").fetchall()
        for row in rows:
            full = self.db.get_item_with_stats(row["item_key"])
            if not full:
                continue
            ev = self.score_item(full, class_name=cls, alignment=align, level=lvl)
            if not (ev.identified and ev.usable and ev.slot):
                continue
            by_slot.setdefault(ev.slot, []).append((ev.score, full, ev))

        for cands in by_slot.values():
            cands.sort(key=lambda tup: (tup[0], str(tup[2].name)), reverse=True)

        def _make_entry(slot_name: str, tup: tuple[float, dict[str, Any], ItemEvaluation]) -> dict[str, Any]:
            sc, it, ev_obj = tup
            return {
                "item_key": ev_obj.item_key,
                "name": ev_obj.name,
                "slot": slot_name,
                "score": sc,
                "keyword": self.derive_item_keyword(ev_obj.name, it.get("keywords")),
                "level": it.get("level"),
                "two_handed": (slot_name == "wield" and self.is_two_handed_weapon(it)),
                "evaluation": ev_obj,
            }

        loadout: dict[str, dict[str, Any]] = {}
        hand_slots = {"wield", "dual_wield", "shield", "hold"}

        for slot, cands in sorted(by_slot.items()):
            if slot in hand_slots or not cands:
                continue
            loadout[slot] = _make_entry(slot, cands[0])
            if slot in PAIRED_EQUIP_SLOTS and len(cands) > 1:
                loadout[f"{slot}_2"] = _make_entry(f"{slot}_2", cands[1])

        # Joint hand-cluster optimization: compare legal subsets of {wield, dual_wield, shield, hold}
        wield_cands = by_slot.get("wield", [])
        dual_cands = [c for c in by_slot.get("dual_wield", []) if not self.is_two_handed_weapon(c[1])]
        shield_cands = by_slot.get("shield", [])
        hold_cands = by_slot.get("hold", [])

        wield_2h = [c for c in wield_cands if self.is_two_handed_weapon(c[1])]
        wield_1h = [c for c in wield_cands if not self.is_two_handed_weapon(c[1])]

        candidates_sets: list[tuple[float, dict[str, dict[str, Any]]]] = []

        # Config A: Shield + Hold only (no wielded weapon)
        cfg_a: dict[str, dict[str, Any]] = {}
        if shield_cands:
            cfg_a["shield"] = _make_entry("shield", shield_cands[0])
        if hold_cands:
            cfg_a["hold"] = _make_entry("hold", hold_cands[0])
        if cfg_a:
            candidates_sets.append((sum(v["score"] for v in cfg_a.values()), cfg_a))

        # Config B: Best 2H weapon alone (blocks shield, hold, dual_wield)
        if wield_2h:
            cfg_b = {"wield": _make_entry("wield", wield_2h[0])}
            candidates_sets.append((cfg_b["wield"]["score"], cfg_b))

        # Config C: Best 1H mainhand + best shield + best hold
        if wield_1h:
            cfg_c: dict[str, dict[str, Any]] = {"wield": _make_entry("wield", wield_1h[0])}
            if shield_cands:
                cfg_c["shield"] = _make_entry("shield", shield_cands[0])
            if hold_cands:
                cfg_c["hold"] = _make_entry("hold", hold_cands[0])
            candidates_sets.append((sum(v["score"] for v in cfg_c.values()), cfg_c))

        # Config D: Best distinct (1H mainhand, 1H offhand) dual-wield pair (blocks shield & hold)
        if wield_1h and self._has_dual_wield_unlocked(cls, lvl):
            off_pool = sorted(dual_cands + wield_1h, key=lambda tup: (tup[0], str(tup[2].name)), reverse=True)
            best_pair_score = -1.0
            best_pair: Optional[dict[str, dict[str, Any]]] = None
            for m_tup in wield_1h[:5]:
                m_id = m_tup[2].item_key or m_tup[2].name.lower()
                for o_tup in off_pool:
                    o_id = o_tup[2].item_key or o_tup[2].name.lower()
                    if o_id == m_id:
                        continue
                    pair_score = m_tup[0] + o_tup[0]
                    if pair_score > best_pair_score:
                        best_pair_score = pair_score
                        best_pair = {
                            "wield": _make_entry("wield", m_tup),
                            "dual_wield": _make_entry("dual_wield", o_tup),
                        }
                    break
            if best_pair is not None:
                candidates_sets.append((best_pair_score, best_pair))

        if candidates_sets:
            candidates_sets.sort(
                key=lambda item: (
                    round(item[0], 4),
                    1 if ("shield" in item[1] or "hold" in item[1]) else 0,
                    len(item[1]),
                ),
                reverse=True,
            )
            loadout.update(candidates_sets[0][1])

        return loadout

    def _find_bag_upgrades_for_loadout(
        self,
        loadout: dict[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        bag_map = self.db.get_kv("carried_bag_contents", {}) or {}
        if not isinstance(bag_map, dict) or not bag_map:
            return []
        equipped_by_slot = {g["slot"].lower(): g for g in self.db.get_equipped_gear()}
        equipped_names = {str(g.get("item_name") or "").lower() for g in equipped_by_slot.values()}

        upgrades: list[dict[str, Any]] = []
        for slot, info in loadout.items():
            iname_low = str(info["name"]).lower()
            if iname_low in equipped_names:
                continue
            base_slot = slot[:-2] if slot.endswith("_2") else slot
            cur = equipped_by_slot.get(slot)
            if cur is None and base_slot not in PAIRED_EQUIP_SLOTS:
                cur = equipped_by_slot.get(base_slot)
            if cur is not None and float(cur.get("score") or 0.0) >= float(info["score"]):
                continue
            for b_kw, b_data in bag_map.items():
                if not isinstance(b_data, dict):
                    continue
                for b_it in b_data.get("items") or []:
                    b_name = str(b_it.get("name") or "").lower()
                    if b_name == iname_low or iname_low in b_name or b_name in iname_low:
                        upgrades.append(
                            {
                                "slot": slot,
                                "item_name": info["name"],
                                "item_key": info["item_key"],
                                "keyword": b_it.get("keyword") or info["keyword"],
                                "bag_keyword": b_kw,
                                "score": info["score"],
                            }
                        )
                        break
        return upgrades

    def reevaluate_loadout_if_needed(self) -> dict[str, Any]:
        """Recompute best_known_loadout when flagged by level-up or new item identification."""
        loadout = self.best_known_loadout()
        summary = {
            slot: {
                "item_key": info["item_key"],
                "name": info["name"],
                "score": info["score"],
                "keyword": info["keyword"],
            }
            for slot, info in loadout.items()
        }
        bag_upgrades = self._find_bag_upgrades_for_loadout(loadout)
        self.db.set_kv("best_known_loadout", summary)
        self.db.set_kv("pending_bag_upgrades", bag_upgrades)
        self.db.set_kv("loadout_reeval_needed", False)
        return {
            "reevaluated": True,
            "slots": summary,
            "loadout": loadout,
            "bag_upgrades": bag_upgrades,
        }

    async def apply_best_known_loadout(
        self,
        *,
        available_item_names: Optional[set[str]] = None,
        inspect_bags: bool = True,
    ) -> dict[str, Any]:
        """Attempt to equip upgrades from best_known_loadout, retrieving unlocked gear from bags first."""
        inv_names: set[str] = set()
        if available_item_names is not None:
            inv_names = {str(n).strip().lower() for n in available_item_names if str(n).strip()}
        elif inspect_bags:
            bag_info = await self.inspect_carried_bags()
            inv_names = {str(it["name"]).strip().lower() for it in bag_info["inventory"].items if str(it.get("name") or "").strip()}

        bag_map = self.db.get_kv("carried_bag_contents", {}) or {}
        bag_lookup: dict[str, str] = {}
        if isinstance(bag_map, dict):
            for b_kw, b_data in bag_map.items():
                if not isinstance(b_data, dict):
                    continue
                for b_it in b_data.get("items") or []:
                    b_name = str(b_it.get("name") or "").strip().lower()
                    if b_name and b_name not in bag_lookup:
                        bag_lookup[b_name] = str(b_kw)

        loadout = self.best_known_loadout()
        equipped: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        def _is_available(item_name: str) -> bool:
            nl = item_name.lower()
            in_bag = nl in bag_lookup or any(nl in bn or bn in nl for bn in bag_lookup)
            # Catalogued items are not proof of possession. Only items confirmed in the
            # current inventory snapshot or a known carried bag may be attempted.
            return nl in inv_names or in_bag

        # If transitioning from an equipped 2H weapon to a multi-piece 1H+(shield/hold/dual_wield) set
        # whose joint score exceeds the 2H weapon, remove the 2H weapon first so individual pieces equip cleanly.
        cur_gear = {g["slot"].lower(): g for g in self.db.get_equipped_gear()}
        cur_wield = cur_gear.get("wield")
        hand_slots = ("wield", "dual_wield", "shield", "hold")
        desired_hand = {
            s: loadout[s]
            for s in hand_slots
            if s in loadout and _is_available(str(loadout[s]["name"]))
        }
        if (
            cur_wield is not None
            and self._is_equipped_slot_two_handed(cur_wield)
            # Never remove the current 2H weapon for a shield/hold-only target:
            # the replacement set must include a verified main-hand weapon.
            and desired_hand.get("wield") is not None
            and not desired_hand["wield"].get("two_handed")
        ):
            cur_hand_score = sum(float(cur_gear[s]["score"]) for s in hand_slots if s in cur_gear)
            desired_hand_score = sum(float(v["score"]) for v in desired_hand.values())
            if desired_hand_score > cur_hand_score and str(cur_wield.get("item_name") or "").lower() != str(desired_hand.get("wield", {}).get("name") or "").lower():
                try:
                    rres = await self.gate.send(
                        f"remove {cur_wield['keyword']}",
                        cooldown_key=f"equipment:remove:wield:{cur_wield['keyword']}",
                    )
                    if rres.outcome == "ok":
                        self._delete_equipped_gear_slot("wield")
                except FailedActionError:
                    pass

        for slot, info in loadout.items():
            name_low = str(info["name"]).lower()
            in_bag_kw: Optional[str] = bag_lookup.get(name_low)
            if in_bag_kw is None:
                for bn, bkw in bag_lookup.items():
                    if name_low in bn or bn in name_low:
                        in_bag_kw = bkw
                        break

            if not _is_available(name_low):
                skipped.append({
                    "slot": slot,
                    "name": info["name"],
                    "reason": "not_confirmed_available",
                })
                continue

            retrieved_from_bag: Optional[str] = None
            if in_bag_kw is not None and name_low not in inv_names:
                ret_res = await self.retrieve_bag_item(info["keyword"], in_bag_kw)
                if not ret_res.get("retrieved"):
                    skipped.append(
                        {
                            "slot": slot,
                            "name": info["name"],
                            "reason": f"bag_retrieve_failed:{ret_res.get('reason')}",
                        }
                    )
                    continue
                retrieved_from_bag = in_bag_kw

            res = await self.equip_if_upgrade(
                info["keyword"], info["item_key"], target_slot=slot
            )
            if res.get("equipped"):
                eq_entry: dict[str, Any] = {
                    "slot": res.get("slot") or slot,
                    "name": info["name"],
                    "score": info["score"],
                }
                if retrieved_from_bag:
                    eq_entry["retrieved_from_bag"] = retrieved_from_bag
                equipped.append(eq_entry)
            else:
                skipped.append({"slot": slot, "name": info["name"], "reason": res.get("reason")})

        self.db.set_kv("pending_bag_upgrades", [])
        self.db.set_kv("loadout_reeval_needed", False)
        return {"equipped": equipped, "skipped": skipped, "loadout": loadout}

    def assess_gear_coverage(
        self, player_state: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Evaluate current weapon and baseline armor coverage from equipped_gear."""
        _ = player_state
        try:
            gear = self.db.get_equipped_gear()
        except Exception:
            gear = []
        slots = {str(g.get("slot") or "").strip().lower() for g in gear if g.get("slot")}
        weapon_slots = {"wield", "wielded", "main_hand", "weapon", "dual_wield"}
        has_weapon = bool(slots & weapon_slots)
        armor_count = sum(
            1
            for g in gear
            if str(g.get("slot") or "").strip().lower() not in (weapon_slots | {"light"})
        )
        baseline_armor = armor_count >= 2
        return {
            "has_weapon": has_weapon,
            "armor_count": armor_count,
            "baseline_armor": baseline_armor,
            "gear_satisfied": bool(has_weapon and baseline_armor),
            "equipped_count": len(gear),
            "slots": sorted(slots),
        }

    def find_reachable_gear_upgrade(
        self,
        player_state: Optional[dict[str, Any]] = None,
        *,
        mapper: Optional[Any] = None,
        supplies: Optional[Any] = None,
        min_upgrade_value: float = 1.0,
    ) -> Optional[dict[str, Any]]:
        """Find a verified, reachable gear upgrade from carried bags or affordable shops."""
        _ = mapper
        st = player_state or self.db.get_character_state()
        cls = st.get("class_name")
        lvl = st.get("level")
        align = st.get("alignment")
        cur_room = st.get("room_key")

        # 1. Check carried bags / best_known_loadout first (only when cooldown not active)
        bag_map = self.db.get_kv("carried_bag_contents", {}) or {}
        if isinstance(bag_map, dict) and bag_map:
            loadout = self.best_known_loadout(class_name=cls, level=lvl, alignment=align)
            bag_upgrades = self._find_bag_upgrades_for_loadout(loadout)
            for upg in bag_upgrades:
                kw = str(upg.get("keyword") or "").lower()
                b_kw = str(upg.get("bag_keyword") or "").lower()
                if self.gate.is_on_cooldown(f"equipment:get_bag:{b_kw}:{kw}"):
                    continue
                if self.gate.is_on_cooldown(f"equipment:equip:{kw}"):
                    continue
                return {
                    "source": "bag",
                    "action": "equip_inventory_or_bag",
                    "item_name": upg["item_name"],
                    "item_key": upg.get("item_key"),
                    "slot": upg.get("slot"),
                    "keyword": upg.get("keyword"),
                    "bag_keyword": upg.get("bag_keyword"),
                    "upgrade_value": float(upg.get("score") or 0.0),
                }

        # 2. Check reachable, affordable shops ONLY when item data gate passes
        if not self.has_sufficient_item_data():
            return None

        equipped_by_slot: dict[str, float] = {}
        for g in self.db.get_equipped_gear():
            s = str(g.get("slot") or "").strip().lower()
            equipped_by_slot[s] = max(equipped_by_slot.get(s, 0.0), float(g.get("score") or 0.0))

        gold = int(st.get("gold") or 0)
        copper = int(st.get("total_copper") or 0)
        eff_copper = max(copper, gold * 100) if copper > 0 else gold * 100

        shop_rows = self.db.conn.execute(
            """
            SELECT si.item_name, si.price, si.currency, si.level,
                   s.shopkeeper, s.room_key, s.area
            FROM shop_items si
            JOIN shops s ON s.shop_key = si.shop_key
            """
        ).fetchall()

        best_shop_cand: Optional[dict[str, Any]] = None
        best_rank = (-1, -1.0)
        for row in shop_rows:
            s_room = row["room_key"]
            if not s_room:
                continue
            if cur_room and s_room != cur_room:
                if not find_shortest_path(
                    self.db,
                    cur_room,
                    s_room,
                    avoid_dangerous=True,
                    char_level=lvl,
                    now_utc=self._now_utc(),
                ):
                    continue
            elif not cur_room:
                continue

            price = int(row["price"] or 0)
            currency = str(row["currency"] or "gold").lower()
            if supplies is not None and hasattr(supplies, "can_afford"):
                if not supplies.can_afford(price, currency):
                    continue
            else:
                price_copper = normalize_currency_to_copper(price, currency)
                if price > 0 and eff_copper < price_copper:
                    continue

            matches = self.db.find_items_by_name_or_keyword(row["item_name"])
            for it in matches:
                ev = self.score_item(it, class_name=cls, alignment=align, level=lvl)
                if not (ev.identified and ev.usable and ev.slot):
                    continue
                slot = ev.slot.lower()
                cur_sc = equipped_by_slot.get(slot, 0.0)
                upgrade = round(ev.score - cur_sc, 3)
                if upgrade < float(min_upgrade_value):
                    continue
                kw = self.derive_item_keyword(ev.name, it.get("keywords"))
                if self.gate.is_on_cooldown(f"equipment:buy:{kw}"):
                    continue
                fills_missing = 1 if (slot not in equipped_by_slot) else 0
                rank = (fills_missing, upgrade)
                if rank > best_rank:
                    best_rank = rank
                    best_shop_cand = {
                        "source": "shop",
                        "action": "buy_shop",
                        "item_name": ev.name,
                        "item_key": ev.item_key,
                        "slot": slot,
                        "equipped_score": cur_sc,
                        "candidate_score": ev.score,
                        "upgrade_value": upgrade,
                        "source_type": "shop",
                        "source_name": f"{row['shopkeeper']} ({price} {currency})",
                        "area": row["area"],
                        "room_key": s_room,
                        "price": price,
                        "currency": currency,
                    }
        return best_shop_cand

    async def try_equip_seeded_loot(
        self,
        item_keyword: str,
        item_key: str,
        *,
        help_body: Optional[str] = None,
    ) -> dict[str, Any]:
        """Attempt pre-ID equip ONLY for empty slots from verified starter/seeded sources."""
        item_full = self.db.get_item_with_stats(item_key)
        if not item_full:
            return {"equipped": False, "reason": "item_not_found"}
        if not self._is_starter_or_seeded_item(item_full):
            return {"equipped": False, "reason": "not_seeded_source"}

        ok_pre, why_pre = self.can_wear_before_identify(item_full, help_body=help_body)
        if not ok_pre and why_pre.startswith("weapon_skill_help_missing:"):
            w_type = why_pre.split(":", 1)[1]
            for topic in (w_type, f"{w_type}s", "weapons"):
                cd_key = f"equipment:help:{topic}"
                if self.gate.is_on_cooldown(cd_key):
                    continue
                try:
                    hres = await self.gate.send(f"help {topic}", cooldown_key=cd_key, respect_cooldown=False)
                    if hres.outcome == "ok" and hres.lines:
                        plain = "\n".join(strip_ansi(l) for l in hres.lines)
                        if "no help on" not in plain.lower():
                            self.db.upsert_help_topic(
                                primary_keyword=topic.upper(),
                                min_level=0,
                                aliases=[topic.upper()],
                                keywords_raw=topic.upper(),
                                body_raw_ansi="\n".join(hres.lines),
                                body_plain=plain,
                            )
                            ok_pre, why_pre = self.can_wear_before_identify(item_full, help_body=plain)
                            if ok_pre:
                                break
                except FailedActionError:
                    continue

        if not ok_pre:
            return {"equipped": False, "reason": why_pre}

        slot = why_pre.split(":", 1)[1] if ":" in why_pre else (normalize_wear_slot(item_full.get("wear_location"), item_full.get("item_type")) or "wear")
        # Pre-ID drops only fill empty slots so we never replace verified identified gear
        existing_slot = self.db.get_equipped_gear(slot)
        if existing_slot and slot not in PAIRED_EQUIP_SLOTS:
            return {"equipped": False, "reason": f"slot_already_occupied:{slot}"}

        cmd = self._equip_command_for_slot(slot, item_keyword)
        try:
            wres = await self.gate.send(cmd, cooldown_key=f"equipment:preid_wear:{item_keyword}", respect_cooldown=False)
        except FailedActionError as exc:
            return {"equipped": False, "reason": str(exc)}

        plain_lines = [strip_ansi(l).strip() for l in (wres.lines or []) if strip_ansi(l).strip()]
        refusal = self._extract_wear_restriction_reason(plain_lines)
        if refusal:
            st = self.db.get_character_state()
            cls = str(st.get("class_name") or "unknown").strip().lower()
            self.db.record_item_restriction(
                item_full["name"], cls, refusal, item_key=item_key, raw_line="\n".join(plain_lines)
            )
            return {"equipped": False, "reason": refusal}

        if wres.outcome != "ok":
            return {"equipped": False, "reason": wres.failure_reason or wres.outcome}

        db_slot = slot
        if slot in PAIRED_EQUIP_SLOTS and len(existing_slot) == 1:
            db_slot = f"{slot}_2"
        self.db.upsert_equipped_gear(
            slot=db_slot,
            item_key=item_key,
            item_name=str(item_full["name"]),
            keyword=item_keyword,
            score=1.0,
        )
        hub = getattr(self, "integration", None)
        if hub is not None and hasattr(hub, "emit"):
            try:
                hub.emit(
                    "equipment_changed",
                    {
                        "slot": db_slot,
                        "item_name": str(item_full["name"]),
                        "item_key": item_key,
                        "score": 1.0,
                    },
                    source="equipment.try_equip_seeded_loot",
                )
            except Exception:
                pass
        return {"equipped": True, "slot": db_slot, "name": item_full["name"], "reason": why_pre}

    def get_equipped_weapon_type(self) -> Optional[str]:
        """Inspect currently equipped wield slot and return normalized weapon/damage type."""
        gear_rows = []
        for slot_name in ("wield", "wielded", "dual_wield"):
            gear_rows.extend(self.db.get_equipped_gear(slot_name))
        if not gear_rows:
            kv_type = self.db.get_kv("equipped_weapon_type")
            return str(kv_type).strip().lower() if kv_type else None

        for row in gear_rows:
            item_key = row.get("item_key")
            item_name = str(row.get("item_name") or "").strip()
            item_full = self.db.get_item_with_stats(item_key) if item_key else None
            if item_full is None and item_name:
                matches = self.db.find_items_by_name_or_keyword(item_name)
                if matches:
                    item_full = matches[0]
            if item_full is None:
                item_full = {"name": item_name, "item_type": "weapon", "stats": []}

            blob_parts = [
                item_name,
                str(item_full.get("raw_identify_text") or ""),
                str(item_full.get("special_properties") or ""),
            ]
            for stat_lbl, stat_val in item_full.get("stats") or []:
                lbl_l = str(stat_lbl).strip().lower()
                val_l = str(stat_val).strip().lower()
                blob_parts.append(f"{lbl_l} {val_l}")
                if lbl_l in ("weapon_type", "damage_type", "attack_type", "damage"):
                    if any(w in val_l for w in ("pierce", "piercing", "stab", "dagger", "dirk", "stiletto", "knife")):
                        return "pierce"
                    for wt in (*self.WEAPON_TYPES, "slash", "bludgeon", "pierce"):
                        if re.search(rf"\b{wt}\b", val_l):
                            return "pierce" if wt in ("dagger", "dirk", "stiletto", "knife") else wt

            blob = " ".join(blob_parts).lower()
            if re.search(r"\b(pierce|piercing|stab|dagger|dirk|stiletto|knife)\b", blob):
                return "pierce"
            inferred = self._infer_weapon_type(item_full, blob)
            if inferred:
                return inferred
            for dmg_kw in ("slash", "slashing", "bludgeon", "crush", "pound", "whip", "smite"):
                if re.search(rf"\b{dmg_kw}\b", blob):
                    return "slash" if dmg_kw == "slashing" else dmg_kw

        kv_type = self.db.get_kv("equipped_weapon_type")
        return str(kv_type).strip().lower() if kv_type else None

    def _find_primary_bag_keyword(self) -> Optional[str]:
        """Return primary carried bag keyword from cached bag contents or inventory snapshot."""
        bag_map = self.db.get_kv("carried_bag_contents", {}) or {}
        if isinstance(bag_map, dict):
            for k, v in bag_map.items():
                if isinstance(v, dict) and v.get("bag_keyword"):
                    return str(v["bag_keyword"]).strip()
                if str(k).strip():
                    return str(k).strip()
        for it in self.db.get_inventory_snapshot() or []:
            nm = str(it.get("name") or "").strip()
            if nm and self._is_bag_item(nm):
                kw = str(it.get("keyword") or self.derive_item_keyword(nm)).strip()
                if kw:
                    return kw
        return None

    async def verify_and_sacrifice_corpse(
        self,
        *,
        mob_name: Optional[str] = None,
        room_key: Optional[str] = None,
        corpse_keyword: str = "corpse",
        has_unlooted_items: bool = False,
        body_part_pending: bool = False,
    ) -> dict[str, Any]:
        """Verify `help sacrifice` syntax via CommandGate, ensure corpse is safe to sacrifice, and `sac corpse`."""
        st = self.db.get_character_state()
        if bool(st.get("in_combat")):
            return {"sacrificed": False, "reason": "in_combat"}
        if has_unlooted_items:
            return {"sacrificed": False, "reason": "unlooted_items_pending"}
        if self.survival.corpse_time_remaining() is not None:
            return {"sacrificed": False, "reason": "own_corpse_recovery_active"}

        char_name = str(st.get("char_name") or "").strip().lower()
        if char_name and mob_name and char_name in mob_name.strip().lower():
            return {"sacrificed": False, "reason": "never_sacrifice_own_corpse"}

        if body_part_pending:
            return {"sacrificed": False, "reason": "body_part_needed"}

        if mob_name:
            m_low = mob_name.strip().lower()
            # Skip sacrifice if an active quest needs an uncollected item from this mob
            q_rows = self.db.conn.execute(
                "SELECT target_mob, target_item FROM quests WHERE status IN ('pending', 'in_progress')"
            ).fetchall()
            for qr in q_rows:
                qm = str(qr["target_mob"] or "").strip().lower()
                qi = str(qr["target_item"] or "").strip().lower()
                if qm and qi and (qm in m_low or m_low in qm):
                    if any(w in qi for w in ("corpse", "head", "pelt", "skin", "heart", "meat", "carcass", "tail", "skull", "fang")):
                        return {"sacrificed": False, "reason": f"quest_corpse_item_needed:{qi}"}

            if bool(self.db.get_kv("cook_harvest_needed")) and self.db.get_cooking_sources(mob_name):
                return {"sacrificed": False, "reason": "cooking_body_part_needed"}

        # Strictly verify `help sacrifice` / `help sac` via CommandGate first
        body: Optional[str] = None
        for topic in ("sacrifice", "sac"):
            cached = self.db.get_help_topic_body(topic)
            if not cached:
                cap = self.db.get_command_capture(f"help {topic}")
                if cap:
                    cached = cap.get("plain_text")
            if cached and cached.strip() and "no help on that word" not in cached.lower():
                body = cached
                break

        if not body:
            for topic in ("sacrifice", "sac"):
                cd_key = f"equipment:help:{topic}"
                if self.gate.is_on_cooldown(cd_key):
                    continue
                try:
                    hres = await self.gate.send(f"help {topic}", cooldown_key=cd_key)
                except FailedActionError:
                    continue
                if hres.outcome == "ok" and hres.lines:
                    raw = "\n".join(hres.lines)
                    plain = "\n".join(strip_ansi(l) for l in hres.lines)
                    if plain.strip() and "no help on that word" not in plain.lower():
                        self.db.save_command_capture(f"help {topic}", raw, plain)
                        self.db.upsert_help_topic(
                            primary_keyword=topic.upper(),
                            min_level=0,
                            aliases=[topic.upper()],
                            keywords_raw=topic.upper(),
                            body_raw_ansi=raw,
                            body_plain=plain,
                        )
                        body = plain
                        break

        if not body or not re.search(r"\b(?:sac|sacrifice)\b", body, re.IGNORECASE):
            return {"sacrificed": False, "reason": "help_sacrifice_unverified"}

        # Before sacrificing, ensure no coins were left behind due to full carry limit; stow spare gear/scrolls/food into carried bag
        stowed_for_coins: list[str] = []
        bag_kw = self._find_primary_bag_keyword()
        try:
            coin_res = await self.gate.send(
                f"get coins {corpse_keyword.strip() or 'corpse'}",
                cooldown_key=f"equipment:pre_sac_coins:{corpse_keyword.strip().lower()}",
                respect_cooldown=False,
            )
            coin_joined = "\n".join(strip_ansi(l) for l in (coin_res.lines or [])).lower()
            if "can't carry that many" in coin_joined or "cannot carry that many" in coin_joined:
                if bag_kw:
                    snap_items = list(self.db.get_inventory_snapshot() or [])
                    food_kept = False
                    light_kept = False
                    stow_candidates: list[str] = []
                    for it in snap_items:
                        nm = str(it.get("name") or "").strip()
                        kw_it = str(it.get("keyword") or self.derive_item_keyword(nm)).strip()
                        low_it = nm.lower()
                        if not kw_it or kw_it.lower() == bag_kw.lower():
                            continue
                        if "scroll" in low_it:
                            stow_candidates.append(kw_it)
                        elif any(l in low_it for l in ("torch", "lantern", "lamp", "candle")):
                            if light_kept:
                                stow_candidates.append(kw_it)
                            else:
                                light_kept = True
                        elif any(f in low_it for f in ("bread", "ration", "apple", "pear", "steak", "meat", "berry")):
                            if food_kept:
                                stow_candidates.append(kw_it)
                            else:
                                food_kept = True
                    for skw in stow_candidates[:4]:
                        try:
                            pres = await self.gate.send(
                                f"put {skw} {bag_kw}",
                                cooldown_key=f"equipment:stow:{bag_kw}:{skw}",
                                respect_cooldown=False,
                            )
                            if pres.outcome == "ok":
                                stowed_for_coins.append(skw)
                        except FailedActionError:
                            continue
                    if stowed_for_coins:
                        await self.gate.send(
                            f"get coins {corpse_keyword.strip() or 'corpse'}",
                            cooldown_key=f"equipment:pre_sac_coins_retry:{corpse_keyword.strip().lower()}",
                            respect_cooldown=False,
                        )
        except FailedActionError:
            pass

        verb = "sac" if re.search(r"\bsac\b", body, re.IGNORECASE) else "sacrifice"
        cmd = f"{verb} {corpse_keyword.strip() or 'corpse'}"
        cd_key = f"equipment:sac:{corpse_keyword.strip().lower()}"
        if self.gate.is_on_cooldown(cd_key):
            return {"sacrificed": False, "reason": "cooldown"}

        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"sacrificed": False, "command": cmd, "reason": str(exc)}

        if res.outcome != "ok":
            return {
                "sacrificed": False,
                "command": cmd,
                "reason": res.failure_reason or res.outcome,
                "lines": res.lines,
            }

        joined = "\n".join(strip_ansi(l) for l in (res.lines or []))
        if not joined.strip() or any(
            err in joined.lower()
            for err in ("not an acceptable sacrifice", "can't sacrifice that", "don't see", "cannot sacrifice")
        ):
            return {
                "sacrificed": False,
                "command": cmd,
                "reason": joined.strip() or "empty_sacrifice_response",
                "lines": res.lines,
            }

        from dod_bot_pkg.supplies import normalize_currency_to_copper

        copper_gained = 0
        m_coin = re.search(
            r"gives?\s+you\s+(\d+)\s+(copper|silver|electrum|gold|platinum)\s+coins?",
            joined,
            re.IGNORECASE,
        )
        if m_coin:
            amt = int(m_coin.group(1))
            unit = m_coin.group(2).lower()
            copper_gained = normalize_currency_to_copper(amt, unit)
            cur_copper = int(st.get("total_copper") or 0)
            self.db.update_character_vitals(total_copper=cur_copper + copper_gained)

        return {
            "sacrificed": True,
            "command": cmd,
            "copper_gained": copper_gained,
            "stowed_for_coins": stowed_for_coins,
            "mob_name": mob_name,
            "room_key": room_key or st.get("room_key"),
            "lines": res.lines,
        }


