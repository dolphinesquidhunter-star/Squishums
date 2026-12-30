"""Consumables, Order Supplies, Scroll Int-Gating & Stock Planner for Dawn of Demise.

Python 3.10+ stdlib only. Every game command goes strictly through CommandGate.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase, utc_now_iso
from dod_bot_pkg.mapper import find_shortest_path
from dod_bot_pkg.parser import strip_ansi

logger = logging.getLogger("dod_supplies")

TOO_COMPLEX_RE = re.compile(r"\btoo\s+complex\b", re.IGNORECASE)
SCORE_FOR_RE = re.compile(r"\bScore\s+for\s+([A-Za-z][A-Za-z0-9'\-]*)", re.IGNORECASE)
NAME_SCORE_RE = re.compile(r"\bName\s*:\s*([A-Za-z][A-Za-z0-9'\-]*)", re.IGNORECASE)
CLASS_SCORE_RE = re.compile(
    r"\bClass\s*:\s*([A-Za-z][A-Za-z0-9'\- ]*?)(?=\s{2,}|\s*\||\s+[A-Za-z]+\s*:|$|\n)",
    re.IGNORECASE,
)
RACE_SCORE_RE = re.compile(
    r"\bRace\s*:\s*([A-Za-z][A-Za-z0-9'\- ]*?)(?=\s{2,}|\s*\||\s+[A-Za-z]+\s*:|$|\n)",
    re.IGNORECASE,
)
ALIGN_SCORE_RE = re.compile(
    r"\bAlign(?:ment)?\s*:\s*([^\n\r:]+?)(?=\s{2,}|\s+[A-Za-z]+\s*:|$)",
    re.IGNORECASE,
)
STR_SCORE_RE = re.compile(r"\bStrength\s*:\s*(\d+)", re.IGNORECASE)
DEX_SCORE_RE = re.compile(r"\bDexterity\s*:\s*(\d+)", re.IGNORECASE)
CON_SCORE_RE = re.compile(r"\bConstitution\s*:\s*(\d+)", re.IGNORECASE)
INT_SCORE_RE = re.compile(r"\bIntelligence\s*:\s*(\d+)", re.IGNORECASE)
WIS_SCORE_RE = re.compile(r"\bWisdom\s*:\s*(\d+)", re.IGNORECASE)
CHA_SCORE_RE = re.compile(r"\bCharisma\s*:\s*(\d+)", re.IGNORECASE)
LUCK_SCORE_RE = re.compile(r"\bLuck\s*:\s*(\d+)", re.IGNORECASE)
ARMOR_SCORE_RE = re.compile(r"\bArmor(?:\s+Class)?\s*:\s*(-?\d+)", re.IGNORECASE)
HP_SCORE_RE = re.compile(r"\b(?:Hitpoints|Hit\s*Points|Hp)\s*:\s*(-?\d+)\s*(?:of|/)\s*(\d+)", re.IGNORECASE)
RES_SCORE_RE = re.compile(r"\b(Mana|Psi(?:onics)?|Blood(?:\s+Points?)?|BP)\s*:\s*(\d+)\s*(?:of|/)\s*(\d+)", re.IGNORECASE)
MV_SCORE_RE = re.compile(r"\bMove(?:ment)?\s*:\s*(\d+)\s*(?:of|/)\s*(\d+)", re.IGNORECASE)
EXP_SCORE_RE = re.compile(r"\bExp(?:erience)?\s*:\s*([\d,]+)", re.IGNORECASE)
TOTAL_COPPER_RE = re.compile(r"\bTotal\s+Copper\s*:\s*([\d,]+)", re.IGNORECASE)
PLATINUM_SCORE_RE = re.compile(r"\bPlatinum\s*:\s*([\d,]+)", re.IGNORECASE)
ELECTRUM_SCORE_RE = re.compile(r"\bElectrum\s*:\s*([\d,]+)", re.IGNORECASE)
GOLD_SCORE_RE = re.compile(r"\bGold\s*:\s*([\d,]+)", re.IGNORECASE)
SILVER_SCORE_RE = re.compile(r"\bSilver\s*:\s*([\d,]+)", re.IGNORECASE)
COPPER_SCORE_RE = re.compile(r"(?<!Total\s)\bCopper\s*:\s*([\d,]+)", re.IGNORECASE)
GLORY_SCORE_RE = re.compile(r"\bGlory\s*:\s*([\d,]+)", re.IGNORECASE)
HITROLL_SCORE_RE = re.compile(r"\bHit(?:roll)?\s*:\s*([+-]?\d+)", re.IGNORECASE)
DAMROLL_SCORE_RE = re.compile(r"\bDam(?:roll|age)?\s*:\s*([+-]?\d+)", re.IGNORECASE)
DEITY_SCORE_RE = re.compile(
    r"\bDeity\s*:\s*([A-Za-z][A-Za-z0-9'\- ]*?)(?=\s{2,}|\s*\||\s+[A-Za-z]+\s*:|$|\n)",
    re.IGNORECASE,
)
FAVOR_SCORE_RE = re.compile(r"\bFavor\s*:\s*([+-]?\d+)", re.IGNORECASE)
MENTAL_STATE_SCORE_RE = re.compile(r"\bMental(?:\s+state)?\s*:\s*([+-]?\d+)", re.IGNORECASE)

CURRENCY_COPPER_MULTIPLIERS: dict[str, int] = {
    "copper": 1,
    "cp": 1,
    "c": 1,
    "silver": 10,
    "sp": 10,
    "s": 10,
    "electrum": 50,
    "ep": 50,
    "gold": 100,
    "gp": 100,
    "g": 100,
    "platinum": 500,
    "plat": 500,
    "pp": 500,
    "p": 500,
}


def normalize_currency_to_copper(amount: Optional[int], currency: str = "gold") -> int:
    """Convert any DoD coin denomination (copper=1, silver=10, electrum=50, gold=100, platinum=500) to copper."""
    if amount is None or int(amount) <= 0:
        return 0
    cur = (currency or "gold").strip().lower()
    if "platinum" in cur or cur in ("p", "plat", "pp"):
        mult = 500
    elif "electrum" in cur or cur in ("ep", "e"):
        mult = 50
    elif "gold" in cur or cur in ("g", "gp"):
        mult = 100
    elif "silver" in cur or cur in ("s", "sp"):
        mult = 10
    elif "copper" in cur or cur in ("c", "cp"):
        mult = 1
    else:
        mult = 100
    return int(amount) * mult
LEVEL_SCORE_RE = re.compile(r"\bLevel\s*:\s*(\d+)", re.IGNORECASE)
PRAC_SCORE_RE = re.compile(r"\bPractice(?:s|\s+sessions?)?\s*:\s*(\d+)", re.IGNORECASE)
TRAIN_SCORE_RE = re.compile(r"\bTrain(?:s|\s+sessions?)?\s*:\s*(\d+)", re.IGNORECASE)
POS_SCORE_RE = re.compile(
    r"(?:\bPosition\s*:\s*|\bYou\s+are\s+)(standing|resting|sleeping|sitting|fighting|stunned|incapacitated|mortally\s+wounded)\b",
    re.IGNORECASE,
)

SPELL_LINE_RE = re.compile(r"Spell\s+\d+\s*:\s*([^\n\r]+)", re.IGNORECASE)
LEVEL_VAL_RE = re.compile(r"level\s+(?:is\s+)?(\d+)", re.IGNORECASE)
PRICE_VAL_RE = re.compile(r"value\s+(?:is\s+)?(\d+)", re.IGNORECASE)
SHOP_LIST_PRICE_RE = re.compile(
    r"\[\s*(\d+)\s+(\d+)\s+([^\]]+)\]\s*(.+)$"
)

HEAL_KEYWORDS = (
    "restoration",
    "heal",
    "cure critical",
    "cure serious",
    "cure light",
    "refresh",
    "regenerate",
)
CURE_POISON_KEYWORDS = (
    "cure poison",
    "neutralize poison",
)
MANA_RESTORE_KEYWORDS = (
    "restore mana",
    "mana restore",
    "mana",
    "clarity",
)
PSI_RESTORE_KEYWORDS = (
    "restore psi",
    "psi restore",
    "psi",
)
BUFF_KEYWORDS = (
    "sanctuary",
    "bless",
    "armor",
    "stone skin",
    "stoneskin",
    "shield",
    "giant strength",
    "haste",
    "invis",
    "fly",
    "detect invis",
    "detect hidden",
    "fireshield",
    "iceshield",
)

FATAL_CONSUMABLE_RE = re.compile(
    r"\b(?:blood\s+of\s+the\s+martyr|blood_of_the_martyr|instant\s+death|"
    r"kills?\s+you|fatal|lethal|suicide|slay\s+self|death\s+potion)\b",
    re.IGNORECASE,
)
BENIGN_CURE_PHRASE_RE = re.compile(
    r"\b(?:cure\s+poison|neutralize\s+poison|remove\s+curse|cure\s+blind(?:ness)?|"
    r"cure\s+disease|resist\s+poison|poison\s+immunity)\b",
    re.IGNORECASE,
)
HARMFUL_CONSUMABLE_RE = re.compile(
    r"\b(?:poison|curse|blind(?:ness)?|plague|harm|cause\s+(?:light|serious|critical)|"
    r"weaken|energy\s+drain|disease|acid\s+blast|fireball|lightning\s+bolt|"
    r"burning\s+hands|dispel\s+magic|wither)\b",
    re.IGNORECASE,
)
CONSUMABLE_PERM_REJECT_RE = re.compile(
    r"\b(?:cannot|can't)\s+(?:quaff|recite|use|drink)|wrong\s+(?:class|alignment|race)|"
    r"zaps\s+you|too\s+high\s+a?\s*level|you\s+fail\s+to\s+(?:recite|quaff)|"
    r"burns?\s+your|poisons?\s+you|you\s+choke|not\s+a\s+(?:potion|scroll)|"
    r"your\s+alignment\s+prevents|you\s+aren't\s+allowed\b",
    re.IGNORECASE,
)
CONSUMABLE_STOMACH_FULL_RE = re.compile(
    r"your\s+stomach\s+cannot\s+contain\s+any\s+more",
    re.IGNORECASE,
)
CONSUMABLE_NOEFFECT_RE = re.compile(
    r"\b(?:nothing\s+(?:happens|seems\s+to\s+happen)|you\s+do\s+not\s+have|"
    r"you\s+don't\s+have|aren't\s+carrying|you\s+fail\b)",
    re.IGNORECASE,
)
SHOP_BUY_CONFIRM_RE = re.compile(
    r"\b(?:you\s+buy|you\s+now\s+have|hands\s+you|gives\s+you|you\s+receive)\b",
    re.IGNORECASE,
)
SHOP_BUY_REFUSE_RE = re.compile(
    r"\b(?:can't\s+carry|cannot\s+carry|can't\s+afford|cannot\s+afford|"
    r"don't\s+have\s+enough\s+(?:money|gold|coins|copper|silver|platinum)|"
    r"don't\s+sell|doesn't\s+sell|haven't\s+got\s+that|not\s+for\s+sale|"
    r"shop\s+is\s+closed|sorry,\s+we\s+are\s+closed|we\s+are\s+closed|"
    r"closed\s+for\s+the\s+night)\b",
    re.IGNORECASE,
)


def buy_exact_phrase(item_name: Optional[str], keyword: str) -> str:
    """Return multi-word SMAUG buy target when item_name has >=2 non-article words, else keyword."""
    kw = (keyword or "").strip()
    raw = strip_ansi(item_name or "").strip()
    if not raw:
        return kw
    cleaned = re.sub(r"^\(\s*unlimited\s*\)\s*", "", raw, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"^(?:a|an|the|some)\s+", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"['\".,!?;:()\[\]]", " ", cleaned)
    tokens = [t for t in cleaned.split() if t]
    non_stop = [t for t in tokens if t.lower() not in {"of", "the", "a", "an", "some"}]
    if len(non_stop) >= 2:
        return " ".join(tokens)
    return kw or (tokens[-1] if tokens else "")


async def execute_buy_exact(
    gate: CommandGate,
    item_name: Optional[str],
    keyword: str,
    *,
    cooldown_key: str,
    respect_cooldown: bool = True,
) -> tuple[Optional[Any], str, bool]:
    """Execute shop purchase using SMAUG `buy '<multi word>'` first with safe fallback to `buy <kw>`.

    Returns (gate_result, command_used, shop_closed).
    """
    kw = (keyword or "").strip()
    phrase = buy_exact_phrase(item_name, kw)
    candidates: list[str] = []
    if phrase and " " in phrase and phrase.lower() != kw.lower():
        candidates.append(f"buy '{phrase}'")
    if kw:
        candidates.append(f"buy {kw}")
    elif phrase:
        candidates.append(f"buy {phrase}")

    last_res = None
    last_cmd = candidates[-1] if candidates else f"buy {kw}"
    for idx, cmd in enumerate(candidates):
        has_fallback = idx + 1 < len(candidates)
        try:
            res = await gate.send(
                cmd,
                cooldown_key=f"{cooldown_key}:exact" if (has_fallback and " '" in cmd) else cooldown_key,
                respect_cooldown=respect_cooldown,
            )
        except FailedActionError:
            if has_fallback:
                continue
            raise
        last_res = res
        last_cmd = cmd
        joined = "\n".join(strip_ansi(l) for l in (res.lines or []))
        low = joined.lower()
        if any(
            tok in low
            for tok in (
                "shop is closed",
                "sorry, we are closed",
                "come back later",
                "we are closed",
                "closed for the night",
            )
        ):
            return res, cmd, True
        if has_fallback:
            if SHOP_BUY_CONFIRM_RE.search(joined):
                return res, cmd, False
            if SHOP_BUY_REFUSE_RE.search(joined):
                return res, cmd, False
            # Unrecognized response (e.g. "They don't have that." or generic mock "Ok."/[]) -> fallback
            continue
        return res, cmd, False
    return last_res, last_cmd, False


BOOK_OF_THE_LANDS_META: dict[str, Any] = {
    "item_key": "book_of_the_lands",
    "item_name": "Book of the lands",
    "keyword": "book",
    "seller": "Nestor",
    "area": "Knat",
    "needs_verification": True,
    "notes": "UNVERIFIED: sold by Nestor in Knat; must verify path, price/gold, and real command via help/examine.",
}


SEEDED_SUPPLIES: tuple[dict[str, Any], ...] = (
    {
        "item_key": "scarlet_embrace",
        "item_name": "Scarlet Embrace",
        "keyword": "embrace",
        "item_type": "potion",
        "kind": "inventory",
        "role": "healing",
        "effects": ["heal", "heal", "heal"],
        "effect_text": "Spells: 'heal' 'heal' 'heal' (flag: inventory)",
        "source_type": "portal",
        "source_name": "Portal of Scarlet Knights (get embrace skh)",
        "source_room_key": None,
        "price": 7,
        "uses": 3,
        "count": 0,
        "item_level": 10,
        "order_only": True,
        "identified": False,
        "needs_verification": True,
        "raw_text": "Scarlet Embrace Lv10 val 7 flag inventory via Portal of Scarlet Knights (get embrace skh); 'heal' x3; Order members only.",
    },
    {
        "item_key": "aer_isalias_respite",
        "item_name": "Aer'Isalia's respite",
        "keyword": "respite",
        "item_type": "potion",
        "kind": "inventory",
        "role": "mana_restore",
        "effects": ["restore mana", "restore mana", "restore mana"],
        "effect_text": "Spells: 'restore mana' 'restore mana' 'restore mana' (flag: inventory)",
        "source_type": "portal",
        "source_name": "Portal of Scarlet Knights",
        "source_room_key": None,
        "price": 10,
        "uses": 3,
        "count": 0,
        "item_level": 15,
        "order_only": True,
        "identified": False,
        "needs_verification": True,
        "raw_text": "Aer'Isalia's respite Lv15 val 10 flag inventory via Portal of Scarlet Knights; 'restore mana' x3; Order members only.",
    },
    {
        "item_key": "scroll_wehesl",
        "item_name": "a scroll reading 'wehesl'",
        "keyword": "wehesl",
        "item_type": "scroll",
        "kind": "scroll",
        "role": "healing",
        "effects": ["heal"],
        "effect_text": "Spell: 'heal' (magic)",
        "source_type": "shop",
        "source_name": "Nestor",
        "source_room_key": None,
        "price": 15,
        "uses": 1,
        "count": 0,
        "item_level": 1,
        "order_only": False,
        "identified": False,
        "needs_verification": True,
        "raw_text": "Scroll reading 'wehesl' Lv1 val 15 magic 'heal', sold by Nestor in Knat.",
    },
    {
        "item_key": "scroll_inflfi",
        "item_name": "a scroll reading 'inflfi'",
        "keyword": "inflfi",
        "item_type": "scroll",
        "kind": "scroll",
        "role": "buff",
        "effects": ["invis", "fly", "fireball"],
        "effect_text": "Spells: 'invis' 'fly' 'fireball'",
        "source_type": "shop",
        "source_name": "Knat Scroll Shop",
        "source_room_key": None,
        "price": 35,
        "uses": 1,
        "count": 0,
        "item_level": 12,
        "order_only": False,
        "identified": False,
        "needs_verification": True,
        "raw_text": "Scroll reading 'inflfi' Lv12 val 35 'invis' 'fly' 'fireball'.",
    },
    {
        "item_key": "order_psi_mana_creature",
        "item_name": "Order psi/mana creature",
        "keyword": "creature",
        "item_type": "creature",
        "kind": "creature",
        "role": "mana_restore",
        "effects": ["restore mana", "restore psi"],
        "effect_text": "Order psi/mana restoration creature",
        "source_type": "order_creature",
        "source_name": "Order Sanctuary Creature",
        "source_room_key": None,
        "price": 0,
        "uses": 1,
        "count": 0,
        "item_level": 1,
        "order_only": True,
        "identified": False,
        "needs_verification": True,
        "raw_text": "Order psi/mana restoration creature (Order members only, needs verification).",
    },
    {
        "item_key": "book_of_lands_identify",
        "item_name": "Book of Lands",
        "keyword": "lands",
        "item_type": "scroll",
        "kind": "book",
        "role": "identify",
        "effects": ["identify"],
        "effect_text": "Identifies item (sold by Nestor; verify verb/drop/price via list/help/inspect)",
        "source_type": "shop",
        "source_name": "Nestor",
        "source_room_key": None,
        "price": None,
        "uses": 1,
        "count": 0,
        "item_level": None,
        "order_only": False,
        "identified": False,
        "needs_verification": True,
        "use_verb": None,
        "requires_drop": False,
        "raw_text": "UNVERIFIED: Book of Lands (identify book, sold by Nestor; verify via live list/help/inspect).",
    },
    {
        "item_key": "nestor_recall_book",
        "item_name": "Book of Recall (Hilorex)",
        "keyword": "book",
        "item_type": "scroll",
        "kind": "book",
        "role": "recall",
        "effects": ["recall_hilorex"],
        "effect_text": "Recalls to Hilorex (sold by Nestor; verify verb/drop/price via list/help/inspect)",
        "source_type": "shop",
        "source_name": "Nestor",
        "source_room_key": None,
        "price": None,
        "uses": 1,
        "count": 0,
        "item_level": None,
        "order_only": False,
        "identified": False,
        "needs_verification": True,
        "use_verb": None,
        "requires_drop": False,
        "raw_text": "UNVERIFIED: Book of Recall (Hilorex) (recall book, sold by Nestor; verify via live list/help/inspect).",
    },
)

BOOK_OF_THE_LANDS_META: dict[str, Any] = {
    "item_key": "book_of_the_lands",
    "item_name": "Book of the lands",
    "keyword": "book",
    "seller": "Nestor",
    "area": "Knat",
    "needs_verification": True,
    "notes": "UNVERIFIED: sold by Nestor in Knat; must verify path, price/gold, and real command via help/examine.",
}

@dataclass(frozen=True)
class StockTarget:
    healing: int
    mana_restore: int
    buff: int
    reason: str


class SuppliesManager:
    """Manages consumables, Order storage gating, scroll Int gates, and stock planning."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        *,
        equipment: Optional[Any] = None,
        bosses: Optional[Any] = None,
        report_path: str = "docs/supplies_report.txt",
        auto_seed: bool = False,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.equipment = equipment
        self.bosses = bosses
        self.report_path = report_path
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._monotonic_clock = clock
        self._clock = clock or getattr(gate, "_clock", None) or time.monotonic
        self._wall_clock = wall_clock
        self._restock_backoff_until: float = 0.0
        if auto_seed:
            self.seed_unverified_supplies()

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        clk = self._monotonic_clock or getattr(self.gate, "_clock", None)
        if clk is not None and clk is not time.monotonic:
            val = float(clk())
            return val if val >= 1_000_000_000.0 else (1_700_000_000.0 + val)
        return float(time.time())

    def _char_level_for_path(self, player_state: Optional[dict[str, Any]] = None) -> Optional[int]:
        st = player_state or self.db.get_character_state()
        raw_lvl = st.get("level")
        return int(raw_lvl) if raw_lvl is not None else None

    def is_restock_backed_off(self) -> bool:
        now = float(self._clock())
        return now < self._restock_backoff_until

    # ------------------------------------------------------------------
    # 1. Seeded Unverified Facts & Order Membership Flag
    # ------------------------------------------------------------------
    def seed_unverified_supplies(self) -> int:
        existing_keys = {
            row["item_key"]
            for row in self.db.conn.execute("SELECT item_key FROM consumables").fetchall()
        }
        inserted = 0
        for seed in SEEDED_SUPPLIES:
            if seed["item_key"] in existing_keys:
                continue
            self.db.upsert_consumable(
                item_key=seed["item_key"],
                item_name=seed["item_name"],
                keyword=seed["keyword"],
                item_type=seed["item_type"],
                role=seed["role"],
                effects=list(seed["effects"]),
                count=seed["count"],
                identified=seed["identified"],
                raw_text=seed["raw_text"],
                kind=seed["kind"],
                effect_text=seed["effect_text"],
                source_type=seed["source_type"],
                source_name=seed["source_name"],
                source_room_key=seed["source_room_key"],
                price=seed["price"],
                uses=seed["uses"],
                item_level=seed["item_level"],
                order_only=seed["order_only"],
                needs_verification=seed["needs_verification"],
                use_verb=seed.get("use_verb"),
                requires_drop=seed.get("requires_drop"),
            )
            inserted += 1
        return inserted

    def get_reference_supply_catalog(self, role: Optional[str] = None) -> list[dict[str, Any]]:
        """Read immutable supply references; they remain advisory until live verification is stored."""
        wanted = str(role or "").strip().lower()
        references: list[dict[str, Any]] = []
        for reference in SEEDED_SUPPLIES:
            if wanted and str(reference.get("role") or "").strip().lower() != wanted:
                continue
            item = dict(reference)
            item["evidence_class"] = "player_supplied_unverified_reference"
            item["verification_status"] = "not_live_verified"
            item["executable"] = False
            live = self.db.conn.execute(
                "SELECT * FROM consumables WHERE LOWER(item_key)=LOWER(?) LIMIT 1",
                (str(item.get("item_key") or ""),),
            ).fetchone()
            if live is not None:
                item.update(dict(live))
                item["executable"] = bool(item.get("identified")) and not bool(item.get("needs_verification"))
                item["verification_status"] = "live_verified" if item["executable"] else "pending_verification"
            references.append(item)
        return references

    def effective_funds(self) -> tuple[int, int]:
        """Return (effective_gold, effective_copper) factoring Score Total Copper (%g)."""
        st = self.db.get_character_state()
        gold = int(st.get("gold") or 0)
        copper = int(st.get("total_copper") or 0)
        if copper > 0:
            eff_gold = max(gold, copper // 100)
            eff_copper = max(copper, gold * 100)
        else:
            eff_gold = gold
            eff_copper = gold * 100
        return eff_gold, eff_copper

    def can_afford(self, price: Optional[int], currency: str = "gold") -> bool:
        if price is None or int(price) <= 0:
            return True
        need_copper = normalize_currency_to_copper(int(price), currency)
        _, eff_copper = self.effective_funds()
        return eff_copper >= need_copper

    async def _refresh_live_wallet_for_purchase(self) -> Optional[int]:
        """Refresh authoritative score currency; None means the wallet was not observed."""
        try:
            result = await self.gate.send(
                "score", cooldown_key="supplies:purchase_wallet_verify", respect_cooldown=False
            )
        except FailedActionError:
            return None
        if result.outcome != "ok" or not result.lines:
            return None
        updates = self.parse_score_stats(result.lines)
        if "total_copper" not in updates:
            return None
        return int(updates["total_copper"])

    async def _refresh_live_inventory_for_purchase(self) -> Optional[list[dict[str, str]]]:
        """Return a freshly parsed inventory only when the live response has an inventory header."""
        parser = getattr(self.equipment, "parse_inventory_output", None)
        if not callable(parser):
            return None
        try:
            result = await self.gate.send(
                "inventory", cooldown_key="supplies:purchase_inventory_verify", respect_cooldown=False
            )
        except FailedActionError:
            return None
        if result.outcome != "ok" or not result.lines:
            return None
        clean_lines = [strip_ansi(str(line)).strip() for line in result.lines]
        has_header = any(
            line.lower().startswith("you are carrying")
            or re.search(r"\bcarrying\s*(?:\(\s*\d+\s*/\s*\d+\s*\)|\d+\s*/\s*\d+)", line, re.IGNORECASE)
            for line in clean_lines
        )
        if not has_header:
            return None
        try:
            snapshot = parser(result.lines)
        except Exception:
            logger.exception("Live inventory verification parse failed")
            return None
        items = getattr(snapshot, "items", None)
        if not isinstance(items, list):
            return None
        return [
            {"name": str(item.get("name") or ""), "keyword": str(item.get("keyword") or "")}
            for item in items if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]

    @staticmethod
    def _inventory_item_count(items: list[dict[str, str]], item_name: str) -> int:
        def normalize(value: str) -> str:
            cleaned = strip_ansi(str(value or "")).strip().casefold()
            return re.sub(r"^(?:a|an|the|some)\s+", "", cleaned)
        target = normalize(item_name)
        return sum(1 for item in items if normalize(str(item.get("name") or "")) == target)

    async def _verify_live_shop_offer(
        self, room_key: Optional[str], item_name: str
    ) -> Optional[dict[str, Any]]:
        """Require a current room-local list entry; cached shop rows never authorize buys."""
        if not room_key or not item_name:
            return None
        state = self.db.get_character_state()
        if str(state.get("room_key") or "") != str(room_key):
            return None
        try:
            result = await self.gate.send(
                "list", cooldown_key=f"supplies:live_shop_list:{room_key}"
            )
        except FailedActionError:
            return None
        if result.outcome != "ok" or not result.lines:
            return None
        if str(self.db.get_character_state().get("room_key") or "") != str(room_key):
            return None
        from dod_bot_pkg.catalogue import parse_shop_list_output

        def clean_name(value: str) -> str:
            value = strip_ansi(value).strip()
            value = re.sub(r"^\(\s*unlimited\s*\)\s*", "", value, flags=re.IGNORECASE)
            return re.sub(r"^(?:a|an|the|some)\s+", "", value, flags=re.IGNORECASE).strip().casefold()

        wanted = clean_name(item_name)
        rows, _ = parse_shop_list_output(result.lines)
        for row in rows:
            if clean_name(str(row.get("item_name") or "")) != wanted:
                continue
            try:
                price = int(row.get("price"))
            except (TypeError, ValueError):
                continue
            currency = str(row.get("currency") or "gold").strip().lower()
            if price > 0 and currency in {"copper", "silver", "gold", "platinum"}:
                return {
                    "item_name": str(row.get("item_name") or item_name),
                    "price": price,
                    "currency": currency,
                }
        return None

    def _get_verified_book(self, role: str) -> Optional[dict[str, Any]]:
        for r in self.db.get_all_consumables(include_empty=False, role=role):
            if bool(r.get("needs_verification")):
                continue
            if not bool(r.get("identified")):
                continue
            verb = str(r.get("use_verb") or "").strip().lower()
            if verb not in ("read", "recite"):
                continue
            if int(r.get("count") or 0) > 0:
                return r
        return None

    def has_verified_identify_book(self) -> Optional[dict[str, Any]]:
        return self._get_verified_book("identify")

    def has_verified_recall_book(self) -> Optional[dict[str, Any]]:
        return self._get_verified_book("recall")

    def is_order_member(self) -> bool:
        st = self.db.get_character_state()
        return bool(st.get("order_member"))

    def can_use_scarlet_embrace(self) -> tuple[bool, str]:
        """True ONLY when character is Order member, Lv >= 10, and not blocked."""
        if not self.is_order_member():
            return False, "not_order_member"
        st = self.db.get_character_state()
        lvl = int(st.get("level") or 1)
        if lvl < 10:
            return False, f"level_{lvl}_below_10"
        if bool(self.db.get_kv("scarlet_embrace_blocked")):
            return False, "scarlet_embrace_blocked"
        row = self.db.conn.execute(
            "SELECT order_only, item_level FROM consumables WHERE item_key = 'scarlet_embrace'"
        ).fetchone()
        item_level = row["item_level"] if row and row["item_level"] is not None else 10
        if lvl < int(item_level):
            return False, f"level_{lvl}_below_{item_level}"
        return True, "ok"

    def set_order_membership(self, is_member: bool, order_name: Optional[str] = None) -> None:
        self.db.update_character_vitals(
            order_member=1 if is_member else 0,
            order_name=order_name,
        )

    def can_charisma_swap(self) -> tuple[bool, str]:
        if self.equipment is not None and hasattr(self.equipment, "can_charisma_swap"):
            return self.equipment.can_charisma_swap()
        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        ident_ok = (
            self.db.character_has_usable_skill(
                cls, "identify", lvl, char_name=st.get("char_name")
            )
            or bool(self.db.get_kv("book_of_the_lands_verified"))
        )
        if self.db.get_item_stats_count() < 10 and not ident_ok:
            skips = self.db.get_kv("data_gate_skips", {})
            if not isinstance(skips, dict):
                skips = {}
            reason = "skipped: no item data"
            if skips.get("charisma_swap") != reason:
                logger.info("charisma_swap skipped: no item data")
                skips["charisma_swap"] = reason
                self.db.set_kv("data_gate_skips", skips)
            return False, reason
        return True, "ok"

    def plan_book_of_the_lands_purchase(self) -> dict[str, Any]:
        """Plan buying Book of the lands from Nestor in Knat ONLY when gold/total_copper and a verified path exist."""
        st = self.db.get_character_state()
        cur_room = st.get("room_key")
        eff_gold, copper = self.effective_funds()

        shop_row = self.db.conn.execute(
            """
            SELECT si.item_name, si.price, si.currency, s.shopkeeper, s.room_key, s.area
            FROM shop_items si
            JOIN shops s ON s.shop_key = si.shop_key
            WHERE LOWER(si.item_name) LIKE '%book of the lands%'
               OR LOWER(si.item_name) LIKE '%book of lands%'
               OR (LOWER(s.shopkeeper) LIKE '%nestor%' AND LOWER(si.item_name) LIKE '%book%')
            LIMIT 1
            """
        ).fetchone()
        if not shop_row:
            return {
                "ready": False,
                "reason": "unverified_shop_listing:Nestor_in_Knat_not_catalogued",
                "meta": BOOK_OF_THE_LANDS_META,
                "verification_status": "not_live_verified",
            }

        nestor_room = shop_row["room_key"]
        if not nestor_room:
            return {"ready": False, "reason": "no_verified_room_for_nestor"}

        price = int(shop_row["price"] or 0)
        currency = str(shop_row["currency"] or "gold").lower()
        need_copper = normalize_currency_to_copper(price, currency)
        if price <= 0 or not self.can_afford(price, currency):
            return {
                "ready": False,
                "reason": f"insufficient_funds:have={copper}copper,need={need_copper}copper({price}{currency})",
                "price": price,
                "currency": currency,
                "room_key": nestor_room,
            }

        if not cur_room:
            return {"ready": False, "reason": "current_room_unknown", "room_key": nestor_room}

        path: list[tuple[str, str]] = []
        if cur_room != nestor_room:
            path = (
                find_shortest_path(
                    self.db,
                    cur_room,
                    nestor_room,
                    avoid_dangerous=True,
                    char_level=self._char_level_for_path(st),
                    now_utc=self._now_utc(),
                )
                or []
            )
            if not path:
                return {
                    "ready": False,
                    "reason": f"no_verified_path_to_nestor:{nestor_room}",
                    "room_key": nestor_room,
                }

        return {
            "ready": True,
            "seller": shop_row["shopkeeper"],
            "area": shop_row["area"] or "Knat",
            "room_key": nestor_room,
            "price": price,
            "currency": currency,
            "path": path,
            "item_name": shop_row["item_name"],
        }

    async def verify_book_of_the_lands_usage(
        self, *, item_keyword: str = "book"
    ) -> dict[str, Any]:
        """Inspect real help / examine output for Book of the lands; NEVER guesses a command."""
        await self.ensure_supply_helps_read(["book of the lands", "book"])
        help_body = (
            self.db.get_help_topic_body("book of the lands")
            or self.db.get_help_topic_body("book")
            or ""
        )
        exam_lines: list[str] = []
        try:
            res = await self.gate.send(
                f"examine {item_keyword}",
                cooldown_key=f"supplies:examine:{item_keyword.lower()}",
            )
            if res.outcome == "ok" and res.lines:
                exam_lines = [strip_ansi(l).strip() for l in res.lines if strip_ansi(l).strip()]
        except FailedActionError:
            pass

        combined = "\n".join([help_body] + exam_lines).strip()
        low = combined.lower()
        usage_cmd: Optional[str] = None
        m_cmd = re.search(
            r"\b(?:type|use|command|syntax)\s*[: ]\s*['\"]?([a-z]+(?:\s+[a-z<>']+)?)['\"]?",
            combined,
            re.IGNORECASE,
        )
        if m_cmd:
            usage_cmd = m_cmd.group(1).strip()

        verified = bool(
            combined
            and ("identify" in low or "identifies" in low)
            and usage_cmd is not None
        )
        if verified:
            self.db.set_kv("book_of_the_lands_verified", {"command": usage_cmd, "text": combined[:400]})
        return {
            "verified": verified,
            "usage_command": usage_cmd,
            "help_found": bool(help_body.strip()),
            "examine_lines": exam_lines,
        }

    # ------------------------------------------------------------------
    # 2. Help Verification (`clans`, `orders`, `recite`, `quaff`) & Score Stats
    # ------------------------------------------------------------------
    async def ensure_supply_helps_read(self, topics: Optional[list[str]] = None) -> dict[str, Optional[str]]:
        st = self.db.get_character_state()
        target_topics = list(topics or ["clans", "orders", "recite", "quaff"])
        if st.get("order_name"):
            ord_name = str(st["order_name"]).strip().lower()
            if ord_name and ord_name not in [t.lower() for t in target_topics]:
                target_topics.append(ord_name)

        results: dict[str, Optional[str]] = {}
        for topic in target_topics:
            body = self.db.get_help_topic_body(topic)
            if body is None:
                cd_key = f"supplies:help:{topic.lower()}"
                if not self.gate.is_on_cooldown(cd_key):
                    cmd = f"help '{topic}'" if " " in topic else f"help {topic}"
                    try:
                        res = await self.gate.send(cmd, cooldown_key=cd_key)
                        if res.outcome == "ok" and res.lines:
                            raw = "\n".join(res.lines)
                            body = "\n".join(strip_ansi(l) for l in res.lines)
                            self.db.save_command_capture(cmd, raw, body)
                            self.db.upsert_help_topic(
                                primary_keyword=topic.upper(),
                                min_level=0,
                                aliases=[topic.upper()],
                                keywords_raw=topic.upper(),
                                body_raw_ansi=raw,
                                body_plain=body,
                            )
                    except FailedActionError:
                        pass
            results[topic.lower()] = body
        return results

    def parse_score_stats(self, lines: list[str]) -> dict[str, Any]:
        """Extract all live DoD `score` fields and persist to character_state."""
        joined = "\n".join(strip_ansi(l) for l in lines)
        updates: dict[str, Any] = {}

        m_name = NAME_SCORE_RE.search(joined) or SCORE_FOR_RE.search(joined)
        if m_name:
            updates["char_name"] = m_name.group(1).strip()
        m_cls = CLASS_SCORE_RE.search(joined)
        if m_cls:
            updates["class_name"] = m_cls.group(1).strip()
        else:
            m_sf_cls = re.search(
                r"\bScore\s+for\s+[A-Za-z][A-Za-z0-9'\-]*\s+the\s+([A-Za-z][A-Za-z0-9'\- ]+?)(?=,|\blevel\b|$|\n)",
                joined,
                re.IGNORECASE,
            )
            if m_sf_cls:
                updates["class_name"] = m_sf_cls.group(1).strip()
        m_race = RACE_SCORE_RE.search(joined)
        if m_race:
            updates["race"] = m_race.group(1).strip()
        m_lvl = LEVEL_SCORE_RE.search(joined)
        if m_lvl:
            updates["level"] = int(m_lvl.group(1))
        else:
            m_sf_lvl = re.search(r"\bScore\s+for\b[^\n\r]*?\blevel\s+(\d+)\b", joined, re.IGNORECASE)
            if m_sf_lvl:
                updates["level"] = int(m_sf_lvl.group(1))

        m_align = ALIGN_SCORE_RE.search(joined)
        if m_align:
            raw_al = m_align.group(1).strip()
            m_num_only = re.fullmatch(r"([+-]?\d+)", raw_al)
            if m_num_only:
                updates["alignment"] = int(m_num_only.group(1))
            else:
                m_paren = re.search(r"\(([+-]?\d+)\)", raw_al)
                if m_paren:
                    updates["alignment"] = int(m_paren.group(1))
                    label = raw_al[: m_paren.start()].strip()
                else:
                    label = raw_al
                label = re.sub(r"^you\s+are\s+", "", label, flags=re.IGNORECASE)
                label = re.sub(r"[^A-Za-z _-]+$", "", label).strip().lower()
                if label:
                    updates["alignment_label"] = label

        for col, pat in (
            ("strength", STR_SCORE_RE),
            ("dexterity", DEX_SCORE_RE),
            ("constitution", CON_SCORE_RE),
            ("intelligence", INT_SCORE_RE),
            ("wisdom", WIS_SCORE_RE),
            ("charisma", CHA_SCORE_RE),
            ("luck", LUCK_SCORE_RE),
            ("armor", ARMOR_SCORE_RE),
            ("practice_points", PRAC_SCORE_RE),
            ("train_points", TRAIN_SCORE_RE),
        ):
            m_stat = pat.search(joined)
            if m_stat:
                updates[col] = int(m_stat.group(1))

        m_hp = HP_SCORE_RE.search(joined)
        if m_hp:
            updates["hp_cur"] = int(m_hp.group(1))
            updates["hp_max"] = int(m_hp.group(2))
        m_res = RES_SCORE_RE.search(joined)
        if m_res:
            raw_rt = m_res.group(1).strip().lower()
            if raw_rt.startswith("blood") or raw_rt == "bp":
                norm_rt = "bp"
            elif raw_rt.startswith("psi"):
                norm_rt = "psi"
            else:
                norm_rt = "mana"
            updates["resource_type"] = norm_rt
            updates["resource_cur"] = int(m_res.group(2))
            updates["resource_max"] = int(m_res.group(3))
        m_mv = MV_SCORE_RE.search(joined)
        if m_mv:
            updates["mv_cur"] = int(m_mv.group(1))
            updates["mv_max"] = int(m_mv.group(2))
        m_exp = EXP_SCORE_RE.search(joined)
        if m_exp:
            updates["xp_cur"] = int(m_exp.group(1).replace(",", ""))
        m_cop = TOTAL_COPPER_RE.search(joined)
        m_plat = PLATINUM_SCORE_RE.search(joined)
        m_elec = ELECTRUM_SCORE_RE.search(joined)
        m_gold = GOLD_SCORE_RE.search(joined)
        m_silv = SILVER_SCORE_RE.search(joined)
        m_ccoin = COPPER_SCORE_RE.search(joined)

        if m_cop:
            copper = int(m_cop.group(1).replace(",", ""))
            updates["total_copper"] = copper
            updates["gold"] = copper // 100
            self.db.set_kv("currency_breakdown", {"source": "total_copper", "total_copper": copper})
        elif m_plat or m_elec or m_gold or m_silv or m_ccoin:
            if m_gold and not (m_plat or m_elec or m_silv or m_ccoin):
                g_val = int(m_gold.group(1).replace(",", ""))
                updates["gold"] = g_val
                updates["total_copper"] = g_val * 100
                self.db.set_kv("currency_breakdown", {"source": "gold_only", "platinum": 0, "electrum": 0, "gold": g_val, "silver": 0, "copper": 0, "total_copper": g_val * 100})
            else:
                p_val = int(m_plat.group(1).replace(",", "")) if m_plat else 0
                e_val = int(m_elec.group(1).replace(",", "")) if m_elec else 0
                g_val = int(m_gold.group(1).replace(",", "")) if m_gold else 0
                s_val = int(m_silv.group(1).replace(",", "")) if m_silv else 0
                c_val = int(m_ccoin.group(1).replace(",", "")) if m_ccoin else 0
                total_c = p_val * 500 + g_val * 100 + e_val * 50 + s_val * 10 + c_val
                updates["total_copper"] = total_c
                updates["gold"] = total_c // 100
                self.db.set_kv(
                    "currency_breakdown",
                    {
                        "platinum": p_val,
                        "electrum": e_val,
                        "gold": g_val,
                        "silver": s_val,
                        "copper": c_val,
                        "total_copper": total_c,
                    },
                )
        m_glory = GLORY_SCORE_RE.search(joined)
        if m_glory:
            updates["glory"] = int(m_glory.group(1).replace(",", ""))
        m_hit = HITROLL_SCORE_RE.search(joined)
        if m_hit:
            updates["hitroll"] = int(m_hit.group(1))
        m_dam = DAMROLL_SCORE_RE.search(joined)
        if m_dam:
            updates["damroll"] = int(m_dam.group(1))
        m_deity = DEITY_SCORE_RE.search(joined)
        if m_deity:
            deity_val = m_deity.group(1).strip()
            if deity_val and deity_val.lower() not in ("none", "n/a"):
                updates["deity"] = deity_val
        m_favor = FAVOR_SCORE_RE.search(joined)
        if m_favor:
            updates["favor"] = int(m_favor.group(1))
        else:
            from dod_bot_pkg.parser import parse_favor_rank

            f_rank = parse_favor_rank(joined)
            if f_rank is not None:
                updates["favor"] = int(f_rank["approx_score"])
                self.db.set_kv("favor_rank", f_rank["rank"])
        m_ms = MENTAL_STATE_SCORE_RE.search(joined)
        if m_ms:
            updates["mental_state"] = int(m_ms.group(1))
        else:
            from dod_bot_pkg.parser import parse_mental_state_line

            ms_prose = parse_mental_state_line(joined)
            if ms_prose is not None:
                updates["mental_state"] = int(ms_prose)
        m_pos = POS_SCORE_RE.search(joined)
        if m_pos:
            updates["position"] = re.sub(r"\s+", " ", m_pos.group(1).strip().lower())

        if updates:
            self.db.update_character_vitals(**updates)
        return updates

    async def ensure_score_stats(self) -> dict[str, Any]:
        st = self.db.get_character_state()
        if st.get("intelligence") is not None and st.get("charisma") is not None:
            return {
                "intelligence": st.get("intelligence"),
                "charisma": st.get("charisma"),
                "gold": st.get("gold"),
            }
        try:
            res = await self.gate.send("score", cooldown_key="supplies:score")
            if res.outcome == "ok" and res.lines:
                return self.parse_score_stats(res.lines)
        except FailedActionError:
            pass
        return {}

    # ------------------------------------------------------------------
    # 3. Classification, Verification & Unknown Logging
    # ------------------------------------------------------------------
    @staticmethod
    def classify_consumable_text(text: str) -> tuple[str, list[str], bool]:
        """Classify consumable role and spells/effects; returns (role, effects, known)."""
        low = strip_ansi(text).lower()
        found: list[str] = []
        is_heal = False
        is_cure_poison = False
        is_mana = False
        is_psi = False
        is_buff = False

        if FATAL_CONSUMABLE_RE.search(low):
            return "fatal", ["fatal"], False

        for m in SPELL_LINE_RE.finditer(low):
            sp = m.group(1).strip().strip("'\"")
            if sp:
                found.append(sp)

        for kw in CURE_POISON_KEYWORDS:
            if kw in low:
                found.append(kw)
                is_cure_poison = True
        for kw in HEAL_KEYWORDS:
            if kw in low:
                found.append(kw)
                is_heal = True
        for kw in PSI_RESTORE_KEYWORDS:
            if kw in low:
                found.append(kw)
                is_psi = True
        for kw in MANA_RESTORE_KEYWORDS:
            if kw in low:
                found.append(kw)
                is_mana = True
        for kw in BUFF_KEYWORDS:
            if kw in low:
                found.append(kw)
                is_buff = True

        dedup = list(dict.fromkeys(found))
        cleaned_harm = BENIGN_CURE_PHRASE_RE.sub(" ", low)
        if HARMFUL_CONSUMABLE_RE.search(cleaned_harm):
            return "harmful", dedup, False
        if is_cure_poison and not is_heal:
            return "cure_poison", dedup, True
        if is_heal:
            return "healing", dedup, True
        if is_psi:
            return "psi_restore", dedup, True
        if is_mana:
            return "mana_restore", dedup, True
        if is_buff:
            return "buff", dedup, True
        return "unknown", dedup, False

    def classify_consumable_safety(
        self,
        item: Any,
        *,
        is_order_member: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Classify consumable safety: verified_beneficial, conditional, unknown, conflicting, verified_harmful, known_fatal."""
        order_ok = self.is_order_member() if is_order_member is None else bool(is_order_member)
        if isinstance(item, str):
            item_dict: dict[str, Any] = {
                "item_key": "",
                "item_name": item,
                "raw_text": item,
                "effect_text": item,
                "role": "",
                "identified": True,
                "needs_verification": False,
            }
        else:
            item_dict = dict(item)

        ikey = str(item_dict.get("item_key") or "").lower()
        iname = str(item_dict.get("item_name") or "").lower()
        role = str(item_dict.get("role") or "").lower()
        raw_t = str(item_dict.get("raw_text") or "").lower()
        eff_t = str(item_dict.get("effect_text") or "").lower()
        effs_raw = item_dict.get("effects_json") or item_dict.get("effects") or ""
        if isinstance(effs_raw, list):
            effs_t = " ".join(str(x).lower() for x in effs_raw)
        else:
            effs_t = str(effs_raw).lower()

        blob = f"{ikey} {iname} {raw_t} {eff_t} {effs_t}"
        if FATAL_CONSUMABLE_RE.search(blob) or role == "fatal":
            return {"safety_status": "known_fatal", "usable": False, "reason": "known_fatal_consumable"}

        cleaned_harm = BENIGN_CURE_PHRASE_RE.sub(" ", blob)
        has_harmful = bool(HARMFUL_CONSUMABLE_RE.search(cleaned_harm)) or role in ("harmful", "poison")
        beneficial_roles = ("healing", "mana_restore", "psi_restore", "buff", "cure_poison", "identify", "recall")
        has_beneficial = (
            role in beneficial_roles
            or any(kw in blob for kw in (*HEAL_KEYWORDS, *CURE_POISON_KEYWORDS, *MANA_RESTORE_KEYWORDS, *PSI_RESTORE_KEYWORDS, *BUFF_KEYWORDS))
            or role in ("food", "water")
        )

        if has_harmful and has_beneficial:
            return {"safety_status": "conflicting", "usable": False, "reason": "conflicting_harmful_and_beneficial"}
        if has_harmful:
            return {"safety_status": "verified_harmful", "usable": False, "reason": "verified_harmful_consumable"}

        if not bool(item_dict.get("identified")) or bool(item_dict.get("needs_verification")) or (
            role in ("", "unknown") and not has_beneficial
        ):
            return {"safety_status": "unknown", "usable": False, "reason": "unverified_or_unknown_consumable"}

        cond_re = re.search(
            r"\b(?:only\s+works|good\s+only|evil\s+only|neutral\s+only|anti-(?:good|evil|neutral)|in\s+combat\s+only)\b",
            blob,
        )
        if bool(item_dict.get("order_only")) and not order_ok:
            return {"safety_status": "conditional", "usable": False, "reason": "not_order_member"}
        if cond_re:
            return {"safety_status": "conditional", "usable": False, "reason": f"conditional_restriction:{cond_re.group(0)}"}
        if bool(item_dict.get("order_only")) or bool(item_dict.get("requires_drop")):
            return {"safety_status": "conditional", "usable": True, "reason": "conditional_requirements_met"}
        return {"safety_status": "verified_beneficial", "usable": True, "reason": "verified_beneficial"}

    def verify_consumable_from_lines(
        self,
        *,
        item_key: str,
        item_name: str,
        keyword: str,
        item_type: str,
        lines: list[str],
        count: Optional[int] = None,
        source_type: Optional[str] = None,
        source_name: Optional[str] = None,
        source_room_key: Optional[str] = None,
        price: Optional[int] = None,
        order_only: Optional[bool] = None,
    ) -> dict[str, Any]:
        plain = "\n".join(strip_ansi(l) for l in lines if strip_ansi(l).strip())
        role, effects, known = self.classify_consumable_text(f"{item_name}\n{plain}")
        st = self.db.get_character_state()

        if role in ("fatal", "harmful"):
            self.db.upsert_consumable(
                item_key=item_key,
                item_name=item_name,
                keyword=keyword,
                item_type=item_type,
                role=role,
                effects=effects,
                count=count if count is not None else 0,
                identified=True,
                raw_text=plain,
                kind=item_type.lower(),
                effect_text=", ".join(effects),
                source_type=source_type,
                source_name=source_name,
                source_room_key=source_room_key,
                price=price,
                order_only=order_only,
                needs_verification=False,
                last_verified=utc_now_iso(),
            )
            return {
                "verified": False,
                "item_key": item_key,
                "role": role,
                "safety_status": "known_fatal" if role == "fatal" else "verified_harmful",
                "effects": effects,
            }

        if not known:
            self.db.log_unknown_line(
                raw_ansi="\n".join(lines),
                plain_text=plain or f"unknown_consumable:{item_name}",
                context_mode="supplies",
                room_vnum=st.get("room_vnum"),
                in_combat=bool(st.get("in_combat")),
            )
            return {"verified": False, "role": "unknown", "logged_unknown": True, "item_key": item_key}

        m_lvl = LEVEL_VAL_RE.search(plain)
        m_val = PRICE_VAL_RE.search(plain)
        item_lvl = int(m_lvl.group(1)) if m_lvl else None
        eff_price = price if price is not None else (int(m_val.group(1)) if m_val else None)
        uses = max(1, sum(1 for m in SPELL_LINE_RE.finditer(plain))) if SPELL_LINE_RE.search(plain) else 1

        self.db.upsert_consumable(
            item_key=item_key,
            item_name=item_name,
            keyword=keyword,
            item_type=item_type,
            role=role,
            effects=effects,
            count=count,
            identified=True,
            raw_text=plain,
            kind=item_type.lower(),
            effect_text=", ".join(effects),
            source_type=source_type,
            source_name=source_name,
            source_room_key=source_room_key,
            price=eff_price,
            uses=uses,
            item_level=item_lvl,
            order_only=order_only,
            needs_verification=False,
            last_verified=utc_now_iso(),
        )
        return {
            "verified": True,
            "item_key": item_key,
            "role": role,
            "effects": effects,
            "uses": uses,
            "item_level": item_lvl,
            "price": eff_price,
        }

    def _verify_book_mechanics(
        self,
        *,
        help_bodies: dict[str, Optional[str]],
        inspect_text: str,
    ) -> tuple[Optional[str], bool]:
        """Determine verified (use_verb, requires_drop) strictly from live help/inspect text."""
        help_read = (help_bodies.get("read") or "").lower()
        help_recite = (help_bodies.get("recite") or "").lower()
        help_drop = (help_bodies.get("drop") or "").lower()
        exam_low = inspect_text.lower()

        use_verb: Optional[str] = None
        if re.search(r"\b(?:type|use|command|syntax)\s*[: ]\s*['\"]?recite\b|\brecite\s+<", exam_low):
            use_verb = "recite"
        elif re.search(r"\b(?:type|use|command|syntax)\s*[: ]\s*['\"]?read\b|\bread\s+<", exam_low):
            use_verb = "read"
        elif "recite" in exam_low and "read" not in exam_low:
            use_verb = "recite"
        elif "read" in exam_low and "recite" not in exam_low:
            use_verb = "read"
        elif help_read and ("book" in help_read or "syntax: read" in help_read):
            use_verb = "read"
        elif help_recite and ("book" in help_recite or "scroll" in help_recite or "syntax: recite" in help_recite):
            use_verb = "recite"

        combined = f"{help_read}\n{help_recite}\n{help_drop}\n{exam_low}"
        requires_drop = bool(
            re.search(
                r"(?:drop\s+(?:the\s+|your\s+)?(?:book|scroll|it)|must\s+(?:be\s+)?drop|"
                r"must\s+drop|drop\s+(?:after|when)\s+(?:use|read|recite|empty)|"
                r"needs?\s+to\s+be\s+dropped)",
                combined,
            )
        )
        return use_verb, requires_drop

    async def verify_shop_consumables(
        self,
        shopkeeper: str,
        *,
        room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        from dod_bot_pkg.catalogue import parse_shop_list_output

        help_bodies = await self.ensure_supply_helps_read(["read", "recite", "quaff", "drop"])
        try:
            res = await self.gate.send("list", cooldown_key=f"supplies:list:{shopkeeper.lower()}")
        except FailedActionError as exc:
            return {"ok": False, "reason": str(exc)}
        if res.outcome != "ok":
            return {"ok": False, "reason": res.failure_reason or res.outcome}

        parsed_rows, _ = parse_shop_list_output(res.lines)
        entries: list[dict[str, Any]] = []
        for it in parsed_rows:
            entries.append(
                {
                    "level": it.get("level"),
                    "price": it.get("price"),
                    "item_name": str(it.get("item_name") or "").strip(),
                    "raw": str(it.get("raw_line") or it.get("item_name") or ""),
                }
            )
        if not entries:
            for raw in res.lines:
                clean = strip_ansi(raw).strip()
                m = SHOP_LIST_PRICE_RE.match(clean)
                if not m:
                    continue
                entries.append(
                    {
                        "level": int(m.group(1)),
                        "price": int(m.group(2)),
                        "item_name": m.group(4).strip(),
                        "raw": raw,
                    }
                )

        verified_keys: list[str] = []
        unknown_items: list[str] = []
        existing = self.db.get_all_consumables(include_empty=True)
        for ent in entries:
            item_lvl = ent["level"]
            price = ent["price"]
            item_name = re.sub(
                r"^\(\s*unlimited\s*\)\s*", "", ent["item_name"], flags=re.IGNORECASE
            ).strip()
            raw = ent["raw"]
            low_name = item_name.lower()

            matched = None
            if "book" in low_name and "land" in low_name:
                matched = next((c for c in existing if c["item_key"] == "book_of_lands_identify"), None)
            elif "book" in low_name and ("recall" in low_name or "hilorex" in low_name):
                matched = next((c for c in existing if c["item_key"] == "nestor_recall_book"), None)
            if matched is None:
                matched = next(
                    (
                        c
                        for c in existing
                        if c["keyword"].lower() in low_name or c["item_name"].lower() in low_name
                    ),
                    None,
                )

            if matched:
                is_book = (str(matched.get("kind") or "").lower() == "book") or ("book" in low_name)
                if is_book:
                    kw = matched["keyword"]
                    if matched["item_key"] == "book_of_lands_identify" and "lands" in low_name:
                        kw = "lands"
                    elif matched["item_key"] == "nestor_recall_book":
                        kw = "recall" if "recall" in low_name and "book" not in low_name else "book"

                    inspect_lines: list[str] = []
                    for inspect_cmd in (f"examine {kw}",):
                        cd_i = f"supplies:inspect:{matched['item_key']}"
                        if not self.gate.is_on_cooldown(cd_i):
                            try:
                                ires = await self.gate.send(inspect_cmd, cooldown_key=cd_i)
                                if ires.outcome == "ok" and ires.lines:
                                    inspect_lines = [strip_ansi(l).strip() for l in ires.lines if strip_ansi(l).strip()]
                            except FailedActionError:
                                pass
                    inspect_text = "\n".join(inspect_lines)
                    use_verb, req_drop = self._verify_book_mechanics(
                        help_bodies=help_bodies,
                        inspect_text=inspect_text,
                    )
                    verified_flag = use_verb in ("read", "recite")
                    self.db.upsert_consumable(
                        item_key=matched["item_key"],
                        item_name=item_name,
                        keyword=kw,
                        item_type=matched["item_type"],
                        kind="book",
                        role=matched["role"],
                        count=matched["count"],
                        identified=verified_flag,
                        raw_text=inspect_text or matched.get("raw_text"),
                        source_type="shop",
                        source_name=shopkeeper,
                        source_room_key=room_key,
                        price=price,
                        item_level=item_lvl,
                        needs_verification=not verified_flag,
                        use_verb=use_verb,
                        requires_drop=req_drop,
                        last_verified=utc_now_iso() if verified_flag else None,
                    )
                    if verified_flag:
                        verified_keys.append(matched["item_key"])
                        if matched["item_key"] == "book_of_lands_identify":
                            self.db.set_kv(
                                "book_of_the_lands_verified",
                                {
                                    "command": f"{use_verb} {kw}",
                                    "use_verb": use_verb,
                                    "requires_drop": req_drop,
                                    "item_name": item_name,
                                },
                            )
                else:
                    self.db.upsert_consumable(
                        item_key=matched["item_key"],
                        item_name=item_name,
                        keyword=matched["keyword"],
                        item_type=matched["item_type"],
                        role=matched["role"],
                        count=matched["count"],
                        identified=True,
                        source_type="shop",
                        source_name=shopkeeper,
                        source_room_key=room_key,
                        price=price,
                        item_level=item_lvl,
                        needs_verification=False,
                        last_verified=utc_now_iso(),
                    )
                    verified_keys.append(matched["item_key"])
            elif any(w in low_name for w in ("scroll", "potion", "vial", "elixir", "pill", "philtre", "book")):
                unknown_items.append(strip_ansi(raw).strip())
                self.db.log_unknown_line(
                    raw_ansi=raw,
                    plain_text=strip_ansi(raw).strip(),
                    context_mode="supplies",
                    room_vnum=self.db.get_character_state().get("room_vnum"),
                )

        return {"ok": True, "verified": verified_keys, "unknown_logged": unknown_items}

    async def query_order_storage(self, *, command: str = "look") -> dict[str, Any]:
        """Strictly gated on per-character `order_member` flag. Non-members NEVER query order storage."""
        if not self.is_order_member():
            return {"allowed": False, "reason": "not_order_member"}
        await self.ensure_supply_helps_read(["clans", "orders"])
        try:
            res = await self.gate.send(command, cooldown_key=f"supplies:order:{command.lower()}")
        except FailedActionError as exc:
            return {"allowed": True, "ok": False, "reason": str(exc)}
        return {"allowed": True, "ok": res.outcome == "ok", "lines": res.lines}

    # ------------------------------------------------------------------
    # 4. Scroll Int-Gating (HELP SCRIBE + Permanent per-char block) & Failure Blocklist
    # ------------------------------------------------------------------
    @staticmethod
    def required_scroll_int(item_level: Optional[int]) -> Optional[int]:
        """HELP SCRIBE INT thresholds: <20 unrestricted, 70-80 -> 23, 80-90 -> 24, 90-100 -> 25."""
        if item_level is None:
            return None
        lvl = int(item_level)
        if lvl < 20:
            return None
        if 70 <= lvl <= 79:
            return 23
        if 80 <= lvl <= 89:
            return 24
        if lvl >= 90:
            return 25
        return min(25, 16 + (lvl // 10))

    def record_consumable_failure(
        self,
        item_key: str,
        *,
        character_name: Optional[str] = None,
        reason: str,
        raw_text: str = "",
    ) -> None:
        st = self.db.get_character_state()
        char_name = (character_name or st.get("char_name") or "Player").strip().lower()
        failures = dict(self.db.get_kv("consumable_failures", {}) or {})
        failures[f"{char_name}::{item_key.strip().lower()}"] = {
            "reason": reason,
            "raw_text": raw_text[:200],
            "updated_at": utc_now_iso(),
        }
        self.db.set_kv("consumable_failures", failures)

    def is_consumable_blocked(
        self,
        item_key: str,
        *,
        character_name: Optional[str] = None,
    ) -> tuple[bool, Optional[str]]:
        st = self.db.get_character_state()
        char_name = (character_name or st.get("char_name") or "Player").strip().lower()
        failures = self.db.get_kv("consumable_failures", {}) or {}
        if isinstance(failures, dict):
            entry = failures.get(f"{char_name}::{item_key.strip().lower()}")
            if isinstance(entry, dict):
                return True, str(entry.get("reason") or "consumable_previously_rejected")
        return False, None

    def can_recite_scroll(
        self,
        item_key: str,
        *,
        character_name: Optional[str] = None,
        item_level: Optional[int] = None,
        intelligence: Optional[int] = None,
    ) -> tuple[bool, Optional[str]]:
        st = self.db.get_character_state()
        char_name = (character_name or st.get("char_name") or "Player").strip()
        req = self.db.get_scroll_requirement(item_key, char_name)
        if req and req.get("result") == "too_complex":
            return (
                False,
                f"scroll_too_complex_permanently_blocked(min_int_seen={req.get('min_int_seen')})",
            )
        eff_level = item_level
        if eff_level is None:
            row = self.db.conn.execute(
                "SELECT item_level FROM consumables WHERE LOWER(item_key) = LOWER(?)",
                (item_key,),
            ).fetchone()
            if row and row["item_level"] is not None:
                eff_level = int(row["item_level"])
        req_int = self.required_scroll_int(eff_level)
        eff_int = intelligence if intelligence is not None else st.get("intelligence")
        if req_int is not None and eff_int is not None and int(eff_int) < req_int:
            return (
                False,
                f"scroll_int_gate_blocked(level={eff_level},need_int={req_int},have_int={eff_int})",
            )
        return True, None

    # ------------------------------------------------------------------
    # 5. Combat Healing (vs Flee) & Pre-Fight-Only Mana/Psi Restores
    # ------------------------------------------------------------------
    def _eligible_consumables(
        self,
        *,
        roles: tuple[str, ...],
        in_combat: bool,
        allow_unverified: bool = False,
    ) -> list[dict[str, Any]]:
        st = self.db.get_character_state()
        char_name = (st.get("char_name") or "Player").strip()
        char_lvl = int(st.get("level") or 1)
        order_ok = self.is_order_member()

        rows = self.db.get_all_consumables(include_empty=False)
        out: list[dict[str, Any]] = []
        for r in rows:
            if str(r.get("role") or "").lower() not in roles:
                continue
            if not bool(r.get("identified")):
                continue
            if not allow_unverified and bool(r.get("needs_verification")):
                continue
            safety = self.classify_consumable_safety(r, is_order_member=order_ok)
            if not safety.get("usable"):
                continue
            blocked, _ = self.is_consumable_blocked(r["item_key"], character_name=char_name)
            if blocked:
                continue
            if bool(r.get("order_only")) and not order_ok:
                continue
            if r.get("item_level") is not None and int(r["item_level"]) > char_lvl:
                continue
            if in_combat and str(r.get("role") or "").lower() in ("mana_restore", "psi_restore"):
                continue
            if str(r.get("item_type") or "").lower() == "scroll":
                ok_int, _ = self.can_recite_scroll(
                    r["item_key"],
                    character_name=char_name,
                    item_level=r.get("item_level"),
                    intelligence=st.get("intelligence"),
                )
                if not ok_int:
                    continue
            out.append(r)

        # Rank stronger healing / higher uses / verified first
        def rank_key(item: dict[str, Any]) -> tuple[int, int, int]:
            eff_low = (item.get("effect_text") or item.get("effects_json") or "").lower()
            power = 4 if "restoration" in eff_low else (3 if "heal" in eff_low else (2 if "critical" in eff_low else 1))
            return (power, int(item.get("uses") or 1), int(item.get("count") or 0))

        out.sort(key=rank_key, reverse=True)
        return out

    def _stomach_now_utc(self) -> float:
        wall = getattr(self, "wall_clock", None) or getattr(self.gate, "_wall_clock", None)
        if wall is not None:
            return float(wall())
        clk = getattr(self, "_clock", None)
        if clk is not None:
            val = float(clk())
            return val if val >= 1_000_000_000.0 else (1_700_000_000.0 + val)
        return float(time.time())

    def is_potion_stomach_blocked(self, now_utc: Optional[float] = None) -> tuple[bool, Optional[str]]:
        """Return (True, reason) when thirst>=48, recent meal fullness (<280s), or <60s stomach refusal backoff."""
        raw = self.db.get_kv("stomach_state")
        if not isinstance(raw, dict):
            return False, None
        now_u = float(now_utc) if now_utc is not None else self._stomach_now_utc()
        ref_until = raw.get("refused_until_utc")
        if ref_until is not None:
            try:
                if now_u < float(ref_until):
                    return True, "stomach_refused_backoff"
            except (TypeError, ValueError):
                pass
        food_full = raw.get("food_full_utc")
        if food_full is not None:
            try:
                if (now_u - float(food_full)) < 280.0:
                    return True, "stomach_food_full_block"
            except (TypeError, ValueError):
                pass
        thirst_v = float(raw.get("thirst") if raw.get("thirst") is not None else 46.0)
        upd = raw.get("updated_utc")
        try:
            elapsed = max(0.0, now_u - float(upd)) if upd is not None else 0.0
        except (TypeError, ValueError):
            elapsed = 0.0
        cur_thirst = max(0.0, thirst_v - elapsed / 210.0)
        if int(48 - cur_thirst + 1e-6) <= 0:
            return True, "stomach_thirst_cap_48"
        return False, None

    def record_stomach_event(self, text: str, now_utc: Optional[float] = None) -> dict[str, Any]:
        """Persist stomach/thirst changes from quaff success, nearing-capacity, fullness, or refusal."""
        clean = strip_ansi(str(text or ""))
        now_u = float(now_utc) if now_utc is not None else self._stomach_now_utc()
        raw = self.db.get_kv("stomach_state")
        st = dict(raw) if isinstance(raw, dict) else {"thirst": 46.0, "updated_utc": now_u}
        thirst_v = float(st.get("thirst") if st.get("thirst") is not None else 46.0)
        upd = st.get("updated_utc")
        try:
            elapsed = max(0.0, now_u - float(upd)) if upd is not None else 0.0
        except (TypeError, ValueError):
            elapsed = 0.0
        v = max(0.0, thirst_v - elapsed / 210.0)

        quaff_n = len(re.findall(r"^(?:<[^>]*>\s*)*You quaff ", clean, re.MULTILINE | re.IGNORECASE))
        near = bool(re.search(r"stomach\s+is\s+nearing\s+its\s+capacity", clean, re.IGNORECASE))
        if quaff_n:
            v = min(48.0, max(v + quaff_n, 44.0) if (v + quaff_n) >= 43.5 else 45.0) if near else min(v + quaff_n, 43.0)
            st.pop("food_full_utc", None)
            st.pop("food_since_utc", None)
            st.pop("refused_until_utc", None)
        elif near:
            v = max(v, 44.0)

        if CONSUMABLE_STOMACH_FULL_RE.search(clean):
            st["refused_until_utc"] = now_u + 60.0
            since = st.get("food_since_utc")
            if since is None:
                since = now_u
                st["food_since_utc"] = since
            if v < 46.5 and (now_u - float(since)) < 600.0:
                st["food_full_utc"] = now_u
            else:
                v = max(v, 48.0)

        st["thirst"] = round(float(v), 4)
        st["updated_utc"] = float(now_u)
        self.db.set_kv("stomach_state", st)
        return st

    def select_combat_heal_consumable(
        self,
        *,
        hp_cur: int,
        expected_burst: int,
    ) -> Optional[dict[str, Any]]:
        """At flee_hp, return best heal consumable ONLY if hp_cur > expected_burst; else None (flee)."""
        if expected_burst > 0 and hp_cur <= expected_burst:
            return None
        cands = self._eligible_consumables(roles=("healing",), in_combat=True, allow_unverified=False)
        if not cands:
            return None
        stomach_blocked, _ = self.is_potion_stomach_blocked()
        top = None
        for cand in cands:
            if stomach_blocked and str(cand.get("item_type") or "").lower() == "potion":
                continue
            top = cand
            break
        if top is None:
            return None
        verb = "quaff" if str(top["item_type"]).lower() == "potion" else "recite"
        return {
            "kind": "consumable",
            "item_key": top["item_key"],
            "name": top["item_name"],
            "keyword": top["keyword"],
            "item_type": top["item_type"],
            "command": f"{verb} {top['keyword']}",
        }

    async def use_consumable(
        self,
        role_or_key: str,
        *,
        in_combat: Optional[bool] = None,
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        combat_flag = bool(st.get("in_combat")) if in_combat is None else bool(in_combat)
        char_name = (st.get("char_name") or "Player").strip()
        req_low = role_or_key.strip().lower()

        if combat_flag and req_low in ("mana_restore", "psi_restore", "mana", "psi"):
            return {"used": False, "reason": "mana_psi_restore_prefight_only"}

        rows = self.db.get_all_consumables(include_empty=False)
        item = next((r for r in rows if r["item_key"].lower() == req_low or r["keyword"].lower() == req_low), None)
        if item is None:
            roles_tuple = (req_low,)
            eligible = self._eligible_consumables(roles=roles_tuple, in_combat=combat_flag, allow_unverified=False)
            item = eligible[0] if eligible else None

        if item is None:
            return {"used": False, "reason": f"no_eligible_consumable_for:{req_low}"}

        item_role = str(item.get("role") or "").lower()
        if combat_flag and item_role in ("mana_restore", "psi_restore"):
            return {"used": False, "reason": "mana_psi_restore_prefight_only"}

        if bool(item.get("order_only")) and not self.is_order_member():
            return {"used": False, "reason": "not_order_member"}

        if not bool(item.get("identified")):
            return {"used": False, "reason": "consumable_not_identified"}

        safety = self.classify_consumable_safety(item)
        if not safety.get("usable"):
            return {"used": False, "reason": safety.get("reason"), "safety_status": safety.get("safety_status")}

        blocked, b_reason = self.is_consumable_blocked(item["item_key"], character_name=char_name)
        if blocked:
            return {"used": False, "reason": b_reason}

        char_lvl = int(st.get("level") or 1)
        if item.get("item_level") is not None and int(item["item_level"]) > char_lvl:
            return {"used": False, "reason": f"item_level_{item['item_level']}_exceeds_{char_lvl}"}

        itype = str(item.get("item_type") or "").lower()
        if itype == "potion":
            stomach_blk, stomach_why = self.is_potion_stomach_blocked()
            if stomach_blk:
                return {"used": False, "reason": stomach_why, "stomach_full": True, "item_key": item["item_key"]}
        if itype == "scroll" and st.get("intelligence") is None:
            await self.ensure_score_stats()
            st = self.db.get_character_state()

        if itype == "scroll":
            ok_scroll, s_reason = self.can_recite_scroll(
                item["item_key"],
                character_name=char_name,
                item_level=item.get("item_level"),
                intelligence=st.get("intelligence"),
            )
            if not ok_scroll:
                return {"used": False, "reason": s_reason}

        verb = "quaff" if itype == "potion" else ("recite" if itype == "scroll" else None)
        if verb is None:
            return {"used": False, "reason": f"unsupported_type:{itype}"}

        await self.ensure_supply_helps_read([verb])

        cmd = f"{verb} {item['keyword']}"
        cd_key = f"supplies:use:{item['item_key']}"
        if self.gate.is_on_cooldown(cd_key):
            return {"used": False, "reason": "cooldown_active"}

        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"used": False, "reason": str(exc)}

        joined = "\n".join(strip_ansi(l) for l in res.lines)
        if itype == "scroll" and TOO_COMPLEX_RE.search(joined):
            cur_int = st.get("intelligence")
            self.db.record_scroll_requirement(
                item_key=item["item_key"],
                item_name=item["item_name"],
                character_name=char_name,
                min_int_seen=int(cur_int) if cur_int is not None else None,
                result="too_complex",
                raw_text=joined,
            )
            self.gate.record_failure(cmd, joined, cooldown_key=cd_key)
            return {
                "used": False,
                "reason": "too_complex",
                "min_int_seen": cur_int,
                "item_key": item["item_key"],
            }

        if CONSUMABLE_STOMACH_FULL_RE.search(joined):
            self.record_stomach_event(joined)
            return {
                "used": False,
                "reason": "stomach_cannot_contain_any_more",
                "stomach_full": True,
                "item_key": item["item_key"],
                "lines": res.lines,
            }

        if CONSUMABLE_PERM_REJECT_RE.search(joined):
            self.record_consumable_failure(
                item["item_key"],
                character_name=char_name,
                reason="permanent_use_rejection",
                raw_text=joined,
            )
            self.gate.record_failure(cmd, joined, cooldown_key=cd_key)
            return {
                "used": False,
                "reason": "permanent_use_rejection",
                "item_key": item["item_key"],
                "lines": res.lines,
            }

        if CONSUMABLE_NOEFFECT_RE.search(joined):
            self.gate.record_failure(cmd, joined, cooldown_key=cd_key)
            return {
                "used": False,
                "reason": "consumable_had_no_effect_or_missing",
                "item_key": item["item_key"],
                "lines": res.lines,
            }

        if res.outcome != "ok":
            return {"used": False, "reason": res.failure_reason or res.outcome}

        if not joined.strip():
            return {
                "used": False,
                "reason": "unconfirmed_empty_response",
                "item_key": item["item_key"],
                "lines": res.lines,
            }

        if itype == "potion":
            self.record_stomach_event(joined)

        rem_uses = max(0, int(item.get("uses") or 1) - 1)
        if rem_uses > 0 and int(item.get("uses") or 1) > 1:
            self.db.conn.execute(
                "UPDATE consumables SET uses = ?, updated_at = ? WHERE item_key = ?",
                (rem_uses, utc_now_iso(), item["item_key"]),
            )
            self.db.conn.commit()
            remaining_count = int(item["count"])
        else:
            remaining_count = self.db.decrement_consumable(item["item_key"], 1)

        return {
            "used": True,
            "command": cmd,
            "item_key": item["item_key"],
            "role": item_role,
            "remaining_count": remaining_count,
            "remaining_uses": rem_uses,
        }

    async def use_identify_book(
        self,
        target_item_kw: str,
        *,
        book_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Use a verified identify book (e.g. Nestor's Book of Lands) strictly through CommandGate."""
        book = None
        if book_key:
            cands = [
                r
                for r in self.db.get_all_consumables(include_empty=False, role="identify")
                if r["item_key"] == book_key
                and not bool(r.get("needs_verification"))
                and bool(r.get("identified"))
                and str(r.get("use_verb") or "").strip().lower() in ("read", "recite")
            ]
            book = cands[0] if cands else None
        else:
            book = self.has_verified_identify_book()

        if book is None:
            return {"used": False, "reason": "no_verified_identify_book"}

        verb = str(book.get("use_verb") or "").strip().lower()
        req_drop = bool(book.get("requires_drop"))
        topics = [verb, "drop"] if req_drop else [verb]
        await self.ensure_supply_helps_read(topics)

        st = self.db.get_character_state()
        char_name = (st.get("char_name") or "Player").strip()
        if verb == "recite":
            ok_scroll, s_reason = self.can_recite_scroll(book["item_key"], character_name=char_name)
            if not ok_scroll:
                return {"used": False, "reason": s_reason}

        kw = str(book["keyword"]).strip()
        target_kw = target_item_kw.strip()
        cmd = f"{verb} {kw} {target_kw}"
        cd_key = f"supplies:book_id:{book['item_key']}:{target_kw.lower()}"
        if self.gate.is_on_cooldown(cd_key):
            return {"used": False, "reason": "cooldown_active"}

        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"used": False, "reason": str(exc)}

        joined = "\n".join(strip_ansi(l) for l in res.lines)
        if TOO_COMPLEX_RE.search(joined):
            cur_int = st.get("intelligence")
            self.db.record_scroll_requirement(
                item_key=book["item_key"],
                item_name=book["item_name"],
                character_name=char_name,
                min_int_seen=int(cur_int) if cur_int is not None else None,
                result="too_complex",
                raw_text=joined,
            )
            self.gate.record_failure(cmd, joined, cooldown_key=cd_key)
            return {"used": False, "reason": "too_complex", "lines": res.lines}

        if CONSUMABLE_PERM_REJECT_RE.search(joined) or CONSUMABLE_NOEFFECT_RE.search(joined):
            return {"used": False, "reason": "book_use_refused", "lines": res.lines}

        if CONSUMABLE_PERM_REJECT_RE.search(joined) or CONSUMABLE_NOEFFECT_RE.search(joined):
            return {"used": False, "reason": "book_use_refused", "lines": res.lines}

        if res.outcome != "ok":
            return {"used": False, "reason": res.failure_reason or res.outcome, "lines": res.lines}

        if not joined.strip():
            return {"used": False, "reason": "unconfirmed_empty_response", "lines": res.lines}

        if not joined.strip():
            return {"used": False, "reason": "unconfirmed_empty_response", "lines": res.lines}

        rem_uses = max(0, int(book.get("uses") or 1) - 1)
        if rem_uses > 0 and int(book.get("uses") or 1) > 1:
            self.db.conn.execute(
                "UPDATE consumables SET uses = ?, updated_at = ? WHERE item_key = ?",
                (rem_uses, utc_now_iso(), book["item_key"]),
            )
            self.db.conn.commit()
            remaining_count = int(book["count"])
        else:
            remaining_count = self.db.decrement_consumable(book["item_key"], 1)

        dropped = False
        if req_drop:
            try:
                dres = await self.gate.send(f"drop {kw}", cooldown_key=f"supplies:drop:{book['item_key']}")
                dropped = dres.outcome == "ok"
            except FailedActionError:
                dropped = False

        return {
            "used": True,
            "command": cmd,
            "use_verb": verb,
            "dropped": dropped,
            "item_key": book["item_key"],
            "remaining_count": remaining_count,
            "lines": res.lines,
        }

    async def use_recall_book(
        self,
        *,
        book_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Use a verified recall book (e.g. Nestor's Hilorex recall book) strictly through CommandGate."""
        book = None
        if book_key:
            cands = [
                r
                for r in self.db.get_all_consumables(include_empty=False, role="recall")
                if r["item_key"] == book_key
                and not bool(r.get("needs_verification"))
                and bool(r.get("identified"))
                and str(r.get("use_verb") or "").strip().lower() in ("read", "recite")
            ]
            book = cands[0] if cands else None
        else:
            book = self.has_verified_recall_book()

        if book is None:
            return {"used": False, "reason": "no_verified_recall_book"}

        verb = str(book.get("use_verb") or "").strip().lower()
        req_drop = bool(book.get("requires_drop"))
        topics = [verb, "drop"] if req_drop else [verb]
        await self.ensure_supply_helps_read(topics)

        st = self.db.get_character_state()
        char_name = (st.get("char_name") or "Player").strip()
        if verb == "recite":
            ok_scroll, s_reason = self.can_recite_scroll(book["item_key"], character_name=char_name)
            if not ok_scroll:
                return {"used": False, "reason": s_reason}

        kw = str(book["keyword"]).strip()
        cmd = f"{verb} {kw}"
        cd_key = f"supplies:book_recall:{book['item_key']}"
        if self.gate.is_on_cooldown(cd_key):
            return {"used": False, "reason": "cooldown_active"}

        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"used": False, "reason": str(exc)}

        joined = "\n".join(strip_ansi(l) for l in res.lines)
        if TOO_COMPLEX_RE.search(joined):
            cur_int = st.get("intelligence")
            self.db.record_scroll_requirement(
                item_key=book["item_key"],
                item_name=book["item_name"],
                character_name=char_name,
                min_int_seen=int(cur_int) if cur_int is not None else None,
                result="too_complex",
                raw_text=joined,
            )
            self.gate.record_failure(cmd, joined, cooldown_key=cd_key)
            return {"used": False, "reason": "too_complex", "lines": res.lines}

        if res.outcome != "ok":
            return {"used": False, "reason": res.failure_reason or res.outcome, "lines": res.lines}

        rem_uses = max(0, int(book.get("uses") or 1) - 1)
        if rem_uses > 0 and int(book.get("uses") or 1) > 1:
            self.db.conn.execute(
                "UPDATE consumables SET uses = ?, updated_at = ? WHERE item_key = ?",
                (rem_uses, utc_now_iso(), book["item_key"]),
            )
            self.db.conn.commit()
            remaining_count = int(book["count"])
        else:
            remaining_count = self.db.decrement_consumable(book["item_key"], 1)

        dropped = False
        if req_drop:
            try:
                dres = await self.gate.send(f"drop {kw}", cooldown_key=f"supplies:drop:{book['item_key']}")
                dropped = dres.outcome == "ok"
            except FailedActionError:
                dropped = False

        return {
            "used": True,
            "command": cmd,
            "use_verb": verb,
            "dropped": dropped,
            "item_key": book["item_key"],
            "remaining_count": remaining_count,
            "lines": res.lines,
        }

    # ------------------------------------------------------------------
    # 6. Stock Planning & Restocking
    # ------------------------------------------------------------------
    def compute_stock_targets(self) -> StockTarget:
        st = self.db.get_character_state()
        lvl = int(st.get("level") or 1)
        cls = (st.get("class_name") or "Warrior").strip().lower()
        res_type = (st.get("resource_type") or "mana").strip().lower()

        boss_row = self.db.conn.execute(
            "SELECT MAX(max_burst) AS mb FROM mob_danger_stats WHERE is_boss = 1"
        ).fetchone()
        hardest_burst = int(boss_row["mb"] or 0) if boss_row else 0

        base_heals = 2 + (lvl // 20) + (2 if hardest_burst >= 50 else 0)
        needs_mana = (res_type in ("mana", "psi", "m")) or cls in (
            "mage",
            "cleric",
            "psionicist",
            "druid",
            "augurer",
            "paladin",
            "angel",
        )
        base_mana = (2 + (lvl // 25)) if needs_mana else 0
        base_buffs = 1 + (lvl // 30) + (1 if hardest_burst >= 40 else 0)
        return StockTarget(
            healing=min(8, base_heals),
            mana_restore=min(6, base_mana),
            buff=min(4, base_buffs),
            reason=f"Lv{lvl} hardest_burst={hardest_burst}",
        )

    def current_stock_summary(self) -> dict[str, int]:
        rows = self.db.get_all_consumables(include_empty=False)
        totals = {"healing": 0, "mana_restore": 0, "buff": 0}
        order_ok = self.is_order_member()
        st = self.db.get_character_state()
        char_name = (st.get("char_name") or "Player").strip()
        for r in rows:
            if bool(r.get("order_only")) and not order_ok:
                continue
            if str(r.get("item_type") or "").lower() == "scroll":
                ok_i, _ = self.can_recite_scroll(r["item_key"], character_name=char_name)
                if not ok_i:
                    continue
            role = str(r.get("role") or "").lower()
            if role == "healing":
                totals["healing"] += int(r["count"])
            elif role in ("mana_restore", "psi_restore"):
                totals["mana_restore"] += int(r["count"])
            elif role == "buff":
                totals["buff"] += int(r["count"])
        return totals

    def needs_restock(self) -> Optional[dict[str, Any]]:
        if self.is_restock_backed_off():
            return None
        targets = self.compute_stock_targets()
        stock = self.current_stock_summary()
        deficits = {
            k: max(0, getattr(targets, k) - stock[k])
            for k in ("healing", "mana_restore", "buff")
            if stock[k] < getattr(targets, k)
        }
        if not deficits:
            return None

        st = self.db.get_character_state()
        inv_cur = int(st.get("inventory_count") or 0)
        inv_max = int(st.get("carrying_max") or 20)
        weight_cur = int(st.get("weight_cur") or 0)
        weight_max = st.get("weight_max")
        if inv_cur >= inv_max:
            return None
        if weight_max is not None and weight_cur >= int(weight_max):
            return None

        order_ok = self.is_order_member()
        # Check whether an affordable / reachable source actually exists
        cands = self.db.get_all_consumables(include_empty=True)
        actionable_items: list[dict[str, Any]] = []
        scarlet_ok, _ = self.can_use_scarlet_embrace()
        for c in cands:
            role = str(c.get("role") or "").lower()
            mapped_role = "mana_restore" if role in ("mana_restore", "psi_restore") else role
            if mapped_role not in deficits:
                        continue
            if c.get("item_key") == "scarlet_embrace" and not scarlet_ok:
                        continue
            if bool(c.get("order_only")) and not order_ok:
                        continue
            is_actionable = False
            if c.get("source_type") == "shop" and c.get("source_room_key"):
                # Cached price/stock only nominates a candidate; live list and funds are
                # checked after reaching the seller's room, immediately before buying.
                is_actionable = True
            elif c.get("source_type") in ("portal", "order_storage") and order_ok:
                is_actionable = True
            if is_actionable:
                actionable_items.append(c)
        if not actionable_items:
            return None

        def _preferred_sort(item: dict[str, Any]) -> tuple[int, int, int]:
            key = str(item.get("item_key") or "").lower()
            src = str(item.get("source_type") or "").lower()
            itype = str(item.get("item_type") or "").lower()
            if scarlet_ok and key == "scarlet_embrace":
                return (0, 0, int(item.get("price") or 0))
            if itype == "scroll" and src == "shop":
                return (1, 0 if key == "scroll_wehesl" else 1, int(item.get("price") or 0))
            if src == "shop":
                return (2, 0, int(item.get("price") or 0))
            return (3, 0, int(item.get("price") or 0))

        actionable_items.sort(key=_preferred_sort)

        return {
            "deficits": deficits,
            "targets": targets,
            "stock": stock,
            "carry_free": max(0, inv_max - inv_cur),
            "preferred_items": actionable_items,
        }

    async def restock_supplies(self, *, mapper: Optional[Any] = None) -> dict[str, Any]:
        plan = self.needs_restock()
        if not plan:
            return {"restocked": False, "reason": "no_actionable_deficit"}

        await self.ensure_supply_helps_read(["recite", "quaff"])
        st = self.db.get_character_state()
        order_ok = self.is_order_member()
        scarlet_ok, _ = self.can_use_scarlet_embrace()
        purchased: list[str] = []
        free_slots = int(plan["carry_free"])

        for role, needed in plan["deficits"].items():
            if needed <= 0 or free_slots <= 0:
                break
            cands = [
                c
                for c in self.db.get_all_consumables(include_empty=True)
                if (
                    str(c.get("role") or "").lower() == role
                    or (role == "mana_restore" and str(c.get("role") or "").lower() == "psi_restore")
                )
            ]
            if role == "healing":
                def _heal_restock_priority(item: dict[str, Any]) -> tuple[int, int, int]:
                    key = str(item.get("item_key") or "").lower()
                    src = str(item.get("source_type") or "").lower()
                    itype = str(item.get("item_type") or "").lower()
                    # Prefer Scarlet Embrace ONLY when usable; otherwise buy healing scrolls first
                    if scarlet_ok and key == "scarlet_embrace":
                        return (0, 0, int(item.get("price") or 0))
                    if itype == "scroll" and src == "shop":
                        return (1, 0 if key == "scroll_wehesl" else 1, int(item.get("price") or 0))
                    if src == "shop":
                        return (2, 0, int(item.get("price") or 0))
                    return (3, 0, int(item.get("price") or 0))

                cands.sort(key=_heal_restock_priority)

            for c in cands:
                if c.get("item_key") == "scarlet_embrace" and not scarlet_ok:
                        continue
                if bool(c.get("order_only")) and not order_ok:
                        continue
                safety_c = self.classify_consumable_safety(c, is_order_member=order_ok)
                if safety_c.get("safety_status") in ("known_fatal", "verified_harmful", "conflicting"):
                        continue
                blocked_c, _ = self.is_consumable_blocked(c["item_key"])
                if blocked_c:
                        continue
                if str(c.get("item_type") or "").lower() == "scroll":
                    ok_s, _ = self.can_recite_scroll(c["item_key"], item_level=c.get("item_level"))
                    if not ok_s:
                        continue
                src_room = c.get("source_room_key")
                st_now = self.db.get_character_state()
                cur_room = st_now.get("room_key")
                if src_room and cur_room != src_room:
                    if mapper is None:
                        continue
                    path = find_shortest_path(
                        self.db,
                        cur_room,
                        src_room,
                        avoid_dangerous=True,
                        char_level=self._char_level_for_path(st_now),
                        now_utc=self._now_utc(),
                    )
                    if not path:
                        continue
                    moved_ok = True
                    for d, nxt in path:
                        ok_m, _ = await mapper.step_move(d, expected_to_key=nxt)
                        if not ok_m:
                            moved_ok = False
                            break
                    if not moved_ok:
                        continue

                if c.get("source_type") == "shop":
                    shop_key_cd = f"supplies:shop_shut:{src_room or cur_room or 'shop'}".lower()
                    if hasattr(self.gate, "is_on_cooldown") and self.gate.is_on_cooldown(shop_key_cd):
                        continue
                    # Reconcile room, exact item, live price and currency before any
                    # purchase. Cached shop_items are candidate hints only.
                    live_room = self.db.get_character_state().get("room_key")
                    if str(live_room or "") != str(src_room or ""):
                        continue
                    live_offer = await self._verify_live_shop_offer(src_room, str(c.get("item_name") or ""))
                    if not live_offer:
                        continue
                    live_price = int(live_offer["price"])
                    cur_unit = str(live_offer["currency"])
                    live_wallet = await self._refresh_live_wallet_for_purchase()
                    if live_wallet is None or not self.can_afford(live_price, cur_unit):
                        continue
                    kw = c["keyword"]
                    try:
                        inventory_before = await self._refresh_live_inventory_for_purchase()
                        if inventory_before is None:
                            continue
                        item_name_for_delta = str(live_offer["item_name"])
                        count_before = self._inventory_item_count(inventory_before, item_name_for_delta)
                        if str(self.db.get_character_state().get("room_key") or "") != str(src_room or ""):
                            continue
                        res, _, shop_shut = await execute_buy_exact(
                            self.gate,
                            live_offer["item_name"],
                            kw,
                            cooldown_key=f"supplies:buy:{kw}",
                        )
                        if shop_shut:
                            if hasattr(self.gate, "_cooldowns"):
                                clk = getattr(self.gate, "_clock", None)
                                now_clk = clk() if clk is not None else self._now_utc()
                                self.gate._cooldowns[shop_key_cd.lower()] = (1, now_clk + 300.0)
                            continue
                        if res is None:
                            continue
                        joined_buy = "\n".join(strip_ansi(l) for l in (res.lines or []))
                        if SHOP_BUY_REFUSE_RE.search(joined_buy) or not SHOP_BUY_CONFIRM_RE.search(joined_buy):
                            continue
                        if res.outcome == "ok":
                            inventory_after = await self._refresh_live_inventory_for_purchase()
                            if (
                                inventory_after is None
                                or self._inventory_item_count(inventory_after, item_name_for_delta) <= count_before
                            ):
                                logger.warning(
                                    "Shop buy confirmation lacked a verified inventory increase for %s; "
                                    "leaving purchase accounting unchanged", item_name_for_delta
                                )
                                continue
                            self._debit_currency(live_price, cur_unit)
                            self.db.upsert_consumable(
                                item_key=c["item_key"],
                                item_name=c["item_name"],
                                keyword=kw,
                                item_type=c["item_type"],
                                role=c["role"],
                                count_delta=1,
                                identified=True,
                                needs_verification=False,
                                last_verified=utc_now_iso(),
                            )
                            purchased.append(c["item_key"])
                            free_slots -= 1
                            break
                    except FailedActionError as exc:
                        if "closed" in str(exc).lower() and hasattr(self.gate, "_cooldowns"):
                            clk = getattr(self.gate, "_clock", None)
                            now_clk = clk() if clk is not None else self._now_utc()
                            self.gate._cooldowns[shop_key_cd.lower()] = (1, now_clk + 300.0)
                        continue
                elif c.get("source_type") in ("portal", "order_storage") and order_ok:
                    if c["item_key"] == "scarlet_embrace":
                        cmd = "get embrace skh"
                    else:
                        cmd = f"get {c['keyword']}"
                    try:
                        res = await self.gate.send(cmd, cooldown_key=f"supplies:order_get:{c['item_key']}")
                        if res.outcome == "ok":
                            self.db.upsert_consumable(
                                item_key=c["item_key"],
                                item_name=c["item_name"],
                                keyword=c["keyword"],
                                item_type=c["item_type"],
                                role=c["role"],
                                count_delta=1,
                                identified=True,
                                needs_verification=False,
                                last_verified=utc_now_iso(),
                            )
                            purchased.append(c["item_key"])
                            free_slots -= 1
                            break
                    except FailedActionError:
                        continue

        clk = getattr(self.gate, "_clock", None)
        now_t = clk() if clk is not None else time.monotonic()
        if purchased:
            self._restock_backoff_until = 0.0
        else:
            self._restock_backoff_until = now_t + 120.0
        self.write_supplies_report()
        return {"restocked": len(purchased) > 0, "purchased": purchased}

    def _shop_currency_for_item(self, consumable: dict[str, Any]) -> str:
        explicit = consumable.get("currency")
        if explicit:
            return str(explicit).strip().lower()
        iname = str(consumable.get("item_name") or "").strip()
        src_room = consumable.get("source_room_key")
        if iname:
            row = self.db.conn.execute(
                """
                SELECT si.currency FROM shop_items si
                JOIN shops s ON s.shop_key = si.shop_key
                WHERE LOWER(si.item_name) = LOWER(?)
                  AND (? IS NULL OR s.room_key = ?)
                LIMIT 1
                """,
                (iname, src_room, src_room),
            ).fetchone()
            if row and row["currency"]:
                return str(row["currency"]).strip().lower()
        return "gold"

    def _debit_currency(self, price: int, currency: str = "gold") -> None:
        if price <= 0:
            return
        st = self.db.get_character_state()
        prev_copper = int(st.get("total_copper") or 0)
        _, eff_copper = self.effective_funds()
        cost_c = normalize_currency_to_copper(price, currency)
        new_c = max(0, eff_copper - cost_c)
        if prev_copper > 0 or (new_c % 100) != 0:
            self.db.update_character_vitals(gold=new_c // 100, total_copper=new_c)
        else:
            self.db.update_character_vitals(gold=new_c // 100)

    # ------------------------------------------------------------------
    # 7. Report (`docs/supplies_report.txt`)
    # ------------------------------------------------------------------
    def write_supplies_report(self, path: Optional[str] = None) -> str:
        target = Path(path or self.report_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        st = self.db.get_character_state()
        items = self.db.get_all_consumables(include_empty=True)
        scroll_reqs = self.db.get_scroll_requirements()
        targets = self.compute_stock_targets()
        stock = self.current_stock_summary()

        lines: list[str] = [
            "Dawn of Demise — Consumables & Supplies Report",
            "=" * 54,
            f"Character: {st.get('char_name') or 'Unknown'} (Lv{st.get('level') or '?'}) | "
            f"Int: {st.get('intelligence') or '?'} | Order Member: {bool(st.get('order_member'))}",
            f"Stock Targets ({targets.reason}): heal={stock['healing']}/{targets.healing}, "
            f"mana/psi={stock['mana_restore']}/{targets.mana_restore}, buff={stock['buff']}/{targets.buff}",
            "",
            "1. Supplies Catalogue:",
        ]
        for it in items:
            status = "NEEDS_VERIFICATION" if it.get("needs_verification") else "VERIFIED"
            ord_tag = " [ORDER ONLY]" if it.get("order_only") else ""
            lines.append(
                f"  - [{status}]{ord_tag} {it['item_name']} ({it['item_type']}/{it['role']}) "
                f"qty={it['count']} uses={it.get('uses', 1)} price={it.get('price') or '?'} "
                f"src={it.get('source_name') or it.get('source_type') or 'unknown'}"
            )

        lines.extend(["", "2. Scroll Int Requirements (too complex blocks):"])
        if not scroll_reqs:
            lines.append("  (none recorded)")
        else:
            for sr in scroll_reqs:
                lines.append(
                    f"  - {sr['item_name']} ({sr['character_name']}): result={sr['result']} "
                    f"min_int_seen={sr.get('min_int_seen')}"
                )

        content = "\n".join(lines) + "\n"
        target.write_text(content, encoding="utf-8")
        return content
