"""Survival planner for Dawn of Demise (Python 3.10+ stdlib only).

Handles hunger, thirst, blood-point (bp) fatal-0 protection for vampires/demons,
alignment range monitoring, and 15-minute corpse recovery timing.

All game commands are routed strictly through CommandGate — no hardcoded
blind `eat bread` or `drink`, and no repeating failed options before cooldowns expire.
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError, GateResult
from dod_bot_pkg.db import BotDatabase, valid_utc_epoch as _valid_utc_epoch
from dod_bot_pkg.mapper import find_shortest_path
from dod_bot_pkg.parser import FAVOR_RANKS, FUMBLE_RE, STUN_HOLD_SEC, StreamParser, strip_ansi, strip_item_flags
from dod_bot_pkg.supplies import (
    SHOP_BUY_CONFIRM_RE,
    SHOP_BUY_REFUSE_RE,
    execute_buy_exact,
    normalize_currency_to_copper,
)

HILOREX_APPEAR_RE = re.compile(r"^(.+?)\s+suddenly appears\.?$", re.IGNORECASE)
GET_ITEM_RE = re.compile(r"^You get (.+?)\.$", re.IGNORECASE)
COOK_ITEM_RE = re.compile(r"^You cook (.+?)\.$", re.IGNORECASE)

FOUNTAIN_TEXTS: tuple[str, ...] = (
    "A fancy stone fountain spouts water here.",
)
_HAZARD_LIQUID_RE = re.compile(
    r"\b(?:blood|acid|lava|poison|venom|ichor|bile|slime)\b", re.IGNORECASE
)
_WATER_SOURCE_KEYWORDS: tuple[str, ...] = (
    "fountain",
    "spring",
    "well",
    "stream",
    "pond",
    "basin",
    "trough",
    "waterfall",
    "lake",
    "river",
)
_WELL_WATER_RE = re.compile(
    r"(?:\b(?:a|an|the|stone|old|deep|brick|wooden|ancient|dry|village|town)\s+well\b|\bwell\s+(?:of\s+water|is\s+here|stands\s+here|here)\b)",
    re.IGNORECASE,
)
FOUNTAIN_LINE_RE = re.compile(
    r"\b(?:stone\s+fountain|marble\s+fountain|fountain|spring|stream|pond|basin|trough|waterfall|lake|river)\b|"
    r"(?:\b(?:a|an|the|stone|old|deep|brick|wooden|ancient|dry|village|town)\s+well\b|\bwell\s+(?:of\s+water|is\s+here|stands\s+here|here)\b)",
    re.IGNORECASE,
)

BODY_PART_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\braw meat\b", re.IGNORECASE), "meat"),
    (re.compile(r"\bsteak\b", re.IGNORECASE), "steak"),
    (re.compile(r"\bheart of\b|\bsevered heart\b|\bheart\b", re.IGNORECASE), "heart"),
    (re.compile(r"\bliver of\b|\bsevered liver\b|\bliver\b", re.IGNORECASE), "liver"),
    (re.compile(r"\bslice of\b.*\bmeat\b", re.IGNORECASE), "meat"),
    (re.compile(r"\bhaunch\b", re.IGNORECASE), "haunch"),
    (re.compile(r"\btongue of\b", re.IGNORECASE), "tongue"),
    (re.compile(r"\bbrains of\b", re.IGNORECASE), "brains"),
    (re.compile(r"\bentrails\b", re.IGNORECASE), "entrails"),
)

WATER_CONTAINERS: tuple[str, ...] = (
    "waterskin",
    "skin",
    "canteen",
    "bottle",
    "flask",
    "jug",
    "goblet",
    "cup",
)

EAT_FULLNESS_HINTS: tuple[str, ...] = (
    "too full to eat",
    "already full",
    "not hungry",
    "aren't hungry",
    "no longer hungry",
    "no longer feel hungry",
    "stomach is full",
    "can't eat any more",
    "cannot eat any more",
)

EAT_SUCCESS_HINTS: tuple[str, ...] = (
    "you eat",
    "you devour",
    "savagely devour",
    "you consume",
    "you gobble",
    "you are full",
    "you no longer feel hungry",
    "tastes",
    "satisfying",
) + EAT_FULLNESS_HINTS

DRINK_SUCCESS_HINTS: tuple[str, ...] = (
    "you drink",
    "you are not thirsty",
    "your thirst is quenched",
    "cool",
    "refreshing",
    "too full to drink",
    "already full",
    "aren't thirsty",
    "no longer thirsty",
    "cannot drink more",
    "can't drink any more",
    "long thirst quenching drink",
    "thirst quenching",
)

RECALL_MENU_ONLY_PHRASES: tuple[str, ...] = (
    "possible recall locations",
    "recall point set to:",
    "does not actually recall",
    "sets your recall point",
    "choose recall:",
)

BP_CLASSES = {"vampire", "demon"}
CORPSE_RECOVERY_SECONDS = 900.0  # ~15 real minutes (prefer immediate CR over conflicting 15m/40-60m docs)
FEVER_TTL_SEC = 1800.0
BLIND_FOOD_SKIP_SEC = 600.0
FOOD_SPEND = 12  # max copper budget per stop for food shop purchases (Cartobot FOOD_SPEND)
THIRST_CAP = 48
THIRST_DECAY_SEC = 210.0  # conservative 1 point per 210s (mean ~140s; Half-Troll Thirst_mod 0)
POTION_ROOM = 4
FOOD_BLOCK_SEC = 280.0
STOMACH_REFUSED_BACKOFF_SEC = 60.0
STOMACH_FULL_RE = re.compile(r"your\s+stomach\s+cannot\s+contain\s+any\s+more", re.IGNORECASE)
STOMACH_NEAR_RE = re.compile(r"stomach\s+is\s+nearing\s+its\s+capacity", re.IGNORECASE)
FOUNTAIN_DRINK_FULL_RE = re.compile(r"long\s+thirst\s+quenching\s+drink", re.IGNORECASE)
FOOD_FULL_LINE_RE = re.compile(r"^(?:<[^>]*>\s*)*you\s+are\s+full\.", re.IGNORECASE | re.MULTILINE)
NON_FOOD_SCROLL_POTION_RE = re.compile(r"\b(?:scroll|potion)\b", re.IGNORECASE)
WET_ROOM_PATTERNS: tuple[str, ...] = (
    "An Underground Lake",
    "Sanctuary Lake",
    "A Long Water-filled Tunnel",
)
WET_ROOM_RE = re.compile(
    r"\b(?:an\s+underground\s+lake|.*sanctuary\s+lake|a\s+long\s+water-filled\s+tunnel|"
    r"underwater|submerged|water-filled|deep\s+water)\b",
    re.IGNORECASE,
)
_NPC_SPEECH_OR_PRESENCE_RE = re.compile(
    r"\b(?:says|tells\s+you|asks\s+you|exclaims|whispers|shouts|yells|gossips|chats|"
    r"mutters|grins|laughs|scowls|glances|stands\s+here|is\s+standing\s+here|"
    r"is\s+sitting\s+here|is\s+resting\s+here|is\s+sleeping\s+here|watches\s+over|"
    r"wanders|patrols|is\s+here,\s+fighting|selling)\b",
    re.IGNORECASE,
)
BLIND_FOODS: tuple[str, ...] = (
    "apple",
    "pear",
    "bread",
    "fig",
    "herring",
    "honeycomb",
    "berry",
    "steak",
    "haggis",
    "meat",
    "ration",
    "melon",
)
MIND_DRIFT_THRESHOLD = 20
MIND_RECOVERED_THRESHOLD = 10
_UTC_EPOCH_FLOOR = 1_000_000_000.0
_FAKE_UTC_OFFSET = 1_700_000_000.0

LIGHT_ITEM_RE = re.compile(
    r"\b(?:torch|lantern|lamp|candle|taper|glowstone|sunstone|beacon|firefly|everburning|orb\s+of\s+light|eye\s+of\s+hilorex)\b",
    re.IGNORECASE,
)
BURNABLE_LIGHT_RE = re.compile(
    r"\b(?:torch|lantern|lamp|candle|taper)\b",
    re.IGNORECASE,
)
PERMANENT_LIGHT_HINT_RE = re.compile(
    r"\b(?:everburning|eternal|permanent|eye\s+of\s+hilorex|sunstone|glowstone|orb\s+of\s+light|beacon|firefly)\b",
    re.IGNORECASE,
)


def is_burnable_light_name(name: Optional[str]) -> bool:
    """Return True when a light item is burnable (torch/candle/lantern/lamp/taper) rather than lasting."""
    clean = strip_ansi(str(name or "")).strip()
    if not clean:
        return False
    if PERMANENT_LIGHT_HINT_RE.search(clean):
        return False
    return bool(BURNABLE_LIGHT_RE.search(clean))


def is_permanent_light_name(name: Optional[str]) -> bool:
    """Return True when an equipped or carried light item is non-burnable / lasting."""
    clean = strip_ansi(str(name or "")).strip()
    if not clean:
        return False
    if PERMANENT_LIGHT_HINT_RE.search(clean):
        return True
    return not is_burnable_light_name(clean)
BLIND_OUTPUT_RE = re.compile(
    r"\b(?:you\s+can'?t\s+see\s+anything|you\s+are\s+blind(?:ed)?|too\s+dark\s+to\s+see)\b",
    re.IGNORECASE,
)
DARK_ROOM_RE = re.compile(
    r"\b(?:it\s+is\s+pitch\s+black|pitch\s+black|too\s+dark\s+to\s+see|cannot\s+see\s+a\s+thing)\b",
    re.IGNORECASE,
)
SLEEP_HAZARD_RE = re.compile(
    r"\b(?:you\s+choke|choking|drowning|you\s+are\s+drowning|cannot\s+breathe|can'?t\s+breathe|"
    r"suffocating|poison\s+burns|acid\s+burns|you\s+are\s+burning|scorch(?:es|ing)\s+you|wounds?\s+fester|"
    r"you\s+feel\s+very\s+sick|you\s+shiver\s+and\s+suffer(?:\s+from\s+poison)?)\b",
    re.IGNORECASE,
)
SLEEP_FEVER_RE = re.compile(
    r"\b(?:too\s+feverish\s+to\s+sleep|too\s+sick\s+to\s+sleep|cannot\s+sleep|can'?t\s+sleep|"
    r"too\s+restless\s+to\s+sleep|fever\s+keeps\s+you\s+awake)\b",
    re.IGNORECASE,
)
_CARRY_HEADER_RE = re.compile(r"carrying\s*\(\s*(\d+)\s*/\s*(\d+)\s*\)|carrying\s+(\d+)\s*/\s*(\d+)", re.IGNORECASE)


@dataclass
class SurvivalResult:
    satisfied: bool
    source_used: Optional[str]
    commands_tried: list[str]
    item_used: Optional[str] = None
    reason: Optional[str] = None
    filled_container: Optional[str] = None


class SurvivalPlanner:
    """Fact-driven survival planner backed by BotDatabase + CommandGate."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        clock: Optional[Callable[[], float]] = None,
        bp_safety_buffer: int = 15,
        supplies: Optional[Any] = None,
        run_analyzer: Optional[Any] = None,
        mapper: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        area_readiness: Optional[Any] = None,
        world_intel: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self.bp_safety_buffer = bp_safety_buffer
        self.supplies = supplies
        self.run_analyzer = run_analyzer
        self.mapper = mapper
        self.knowledge = knowledge
        self.area_readiness = area_readiness
        self.world_intel = world_intel
        self._last_create_food_cast_ts: Optional[float] = None
        self._last_inventory_refresh_ok: bool = True

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._monotonic_clock is None or self._monotonic_clock is time.monotonic:
            return float(time.time())
        val = float(self._clock())
        if val >= _UTC_EPOCH_FLOOR:
            return val
        return _FAKE_UTC_OFFSET + val

    def _char_level_for_path(self, player_state: Optional[dict[str, Any]] = None) -> Optional[int]:
        st = player_state or self.db.get_character_state()
        raw_lvl = st.get("level")
        return int(raw_lvl) if raw_lvl is not None else None

    # ------------------------------------------------------------------
    # Stomach fullness & thirst cap for potions (misc.c do_quaff / do_drink)
    # ------------------------------------------------------------------
    def _load_stomach_state(self, now_u: float) -> dict[str, Any]:
        raw = self.db.get_kv("stomach_state")
        if not isinstance(raw, dict):
            return {"thirst": 46.0, "updated_utc": float(now_u)}
        return dict(raw)

    def get_stomach_thirst(self, now_utc: Optional[float] = None) -> float:
        now_u = float(now_utc) if now_utc is not None else self._now_utc()
        st = self._load_stomach_state(now_u)
        v = float(st.get("thirst") if st.get("thirst") is not None else 46.0)
        t = _valid_utc_epoch(st.get("updated_utc"))
        if t is None:
            t = now_u
        return max(0.0, v - max(0.0, now_u - float(t)) / THIRST_DECAY_SEC)

    def get_thirst_potion_room(self, now_utc: Optional[float] = None) -> int:
        return max(0, int(THIRST_CAP - self.get_stomach_thirst(now_utc) + 1e-6))

    def get_potion_room(self, now_utc: Optional[float] = None) -> int:
        now_u = float(now_utc) if now_utc is not None else self._now_utc()
        st = self._load_stomach_state(now_u)
        ref_until = _valid_utc_epoch(st.get("refused_until_utc"))
        if ref_until is not None and now_u < float(ref_until):
            return 0
        food_full = _valid_utc_epoch(st.get("food_full_utc"))
        if food_full is not None and (now_u - float(food_full)) < FOOD_BLOCK_SEC:
            return 0
        return self.get_thirst_potion_room(now_u)

    def is_stomach_potion_blocked(self, now_utc: Optional[float] = None) -> tuple[bool, Optional[str]]:
        now_u = float(now_utc) if now_utc is not None else self._now_utc()
        st = self._load_stomach_state(now_u)
        ref_until = _valid_utc_epoch(st.get("refused_until_utc"))
        if ref_until is not None and now_u < float(ref_until):
            return True, "stomach_refused_backoff"
        food_full = _valid_utc_epoch(st.get("food_full_utc"))
        if food_full is not None and (now_u - float(food_full)) < FOOD_BLOCK_SEC:
            return True, "stomach_food_full_block"
        if self.get_thirst_potion_room(now_u) <= 0:
            return True, "stomach_thirst_cap_48"
        return False, None

    def can_start_potion_round(self, needed_potions: int = POTION_ROOM, now_utc: Optional[float] = None) -> tuple[bool, int]:
        room_left = self.get_potion_room(now_utc)
        return room_left >= max(1, int(needed_potions)), room_left

    def record_stomach_text(self, text: str, now_utc: Optional[float] = None) -> dict[str, Any]:
        """Update persisted stomach/thirst count from DoD fountain, quaff, fullness, or refusal lines."""
        clean = strip_ansi(str(text or ""))
        if not clean.strip():
            return self._load_stomach_state(float(now_utc) if now_utc is not None else self._now_utc())
        now_u = float(now_utc) if now_utc is not None else self._now_utc()
        st = self._load_stomach_state(now_u)
        v = self.get_stomach_thirst(now_u)

        if FOUNTAIN_DRINK_FULL_RE.search(clean):
            v = 49.0  # fountain drink sets thirst to 50; first decay point lands on 48

        quaff_n = len(re.findall(r"^(?:<[^>]*>\s*)*You quaff ", clean, re.MULTILINE | re.IGNORECASE))
        near = bool(STOMACH_NEAR_RE.search(clean))
        if quaff_n:
            st["quaff_seen_utc"] = now_u
            st["quaff_seen_val"] = float(v + quaff_n)
        elif near:
            q_ts = _valid_utc_epoch(st.get("quaff_seen_utc"))
            if q_ts is not None and (now_u - float(q_ts)) < 3.0 and st.get("quaff_seen_val") is not None:
                quaff_n = 1
                v = float(st["quaff_seen_val"]) - 1.0

        if quaff_n:
            if near:
                v = min(float(THIRST_CAP), max(v + quaff_n, 44.0) if (v + quaff_n) >= 43.5 else 45.0)
            else:
                v = min(v + quaff_n, 43.0)
            st.pop("food_full_utc", None)
            st.pop("food_since_utc", None)
            st.pop("refused_until_utc", None)
        elif near:
            v = max(v, 44.0)

        if FOOD_FULL_LINE_RE.search(clean):
            st["food_full_utc"] = now_u
            if _valid_utc_epoch(st.get("food_since_utc")) is None:
                st["food_since_utc"] = now_u

        if STOMACH_FULL_RE.search(clean):
            st["refused_until_utc"] = now_u + STOMACH_REFUSED_BACKOFF_SEC
            since = _valid_utc_epoch(st.get("food_since_utc"))
            if since is None:
                since = now_u
                st["food_since_utc"] = since
            if v < 46.5 and (now_u - float(since)) < 600.0:
                st["food_full_utc"] = now_u
            else:
                v = max(v, float(THIRST_CAP))

        st["thirst"] = round(float(v), 4)
        st["updated_utc"] = float(now_u)
        self.db.set_kv("stomach_state", st)
        return st

    # ------------------------------------------------------------------
    # Food matching & auto-learning
    # ------------------------------------------------------------------
    def match_foods_in_lines(
        self,
        lines: list[str],
        *,
        exclude_npc_speech: bool = True,
    ) -> list[dict[str, Any]]:
        """Match inventory or room lines against known `food_items` rows, excluding NPC speech/presence."""
        foods = self.db.get_food_items()
        # Longest name first so "slice of wayfarer's bread" matches before "bread"
        foods_sorted = sorted(foods, key=lambda f: len(f["name"]), reverse=True)
        matched: list[dict[str, Any]] = []
        seen_names: set[str] = set()

        for raw in lines:
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            if exclude_npc_speech and _NPC_SPEECH_OR_PRESENCE_RE.search(clean):
                continue
            if NON_FOOD_SCROLL_POTION_RE.search(clean):
                continue
            low = clean.lower()
            for food in foods_sorted:
                fname = food["name"].lower()
                fkw = food["eat_keyword"].lower()
                if NON_FOOD_SCROLL_POTION_RE.search(fname) or NON_FOOD_SCROLL_POTION_RE.search(fkw):
                    continue
                requires_full_name = any(
                    fname.startswith(prep)
                    for prep in ("burnt ", "cooked ", "roasted ", "grilled ", "fried ", "baked ")
                )
                matched_name = bool(re.search(rf"\b{re.escape(fname)}\b", low))
                matched_kw = (not requires_full_name) and bool(re.search(rf"\b{re.escape(fkw)}\b", low))
                if matched_name or matched_kw:
                    if fname not in seen_names:
                        seen_names.add(fname)
                        matched.append(
                            {
                                "name": food["name"],
                                "eat_keyword": food["eat_keyword"],
                                "source": food["source"],
                                "matched_line": clean,
                            }
                        )
                    break
        return matched

    def learn_food_if_eaten(
        self,
        item_name: str,
        eat_keyword: str,
        source: str = "auto_learned",
    ) -> None:
        """Persist newly discovered edible items in `food_items`."""
        clean_name = strip_ansi(item_name).strip().lower()
        clean_kw = eat_keyword.strip().lower()
        if not clean_name or not clean_kw:
            return
        if NON_FOOD_SCROLL_POTION_RE.search(clean_name) or NON_FOOD_SCROLL_POTION_RE.search(clean_kw):
            return
        # Strip leading articles if present
        clean_name = re.sub(r"^(?:a|an|the|some)\s+", "", clean_name)
        existing = {f["name"].lower(): f for f in self.db.get_food_items()}
        if clean_name not in existing:
            self.db.upsert_food_item(clean_name, clean_kw, source)

    @staticmethod
    def _derive_keyword(item_name: str) -> str:
        clean = re.sub(r"^(?:a|an|the|some)\s+", "", strip_ansi(item_name).strip().lower())
        tokens = [t.strip(".,!?:;\"'") for t in clean.split() if t.strip(".,!?:;\"'")]
        stop = {"of", "a", "an", "the", "piece", "slice", "chunk"}
        filtered = [t for t in tokens if t not in stop]
        return filtered[-1] if filtered else (tokens[-1] if tokens else "food")

    @staticmethod
    def is_false_empty_inventory_sync(
        lines: list[str],
        *,
        prior_snapshot: Optional[list[dict[str, Any]]] = None,
    ) -> bool:
        """Detect suspicious empty/'Nothing.' inventory output when N>0 or snapshot exists."""
        cleaned = [strip_ansi(r).strip() for r in (lines or []) if strip_ansi(r).strip()]
        if not cleaned:
            return bool(prior_snapshot)
        header_cur: Optional[int] = None
        saw_nothing = False
        saw_real_item = False
        for clean in cleaned:
            low = clean.lower()
            if BLIND_OUTPUT_RE.search(clean):
                return True
            m_c = _CARRY_HEADER_RE.search(clean)
            if m_c:
                header_cur = int(m_c.group(1) or m_c.group(3))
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
            if any(not str(c).lower().startswith("you are carrying") for c in cleaned):
                return True
        return False

    @staticmethod
    def _eat_confirmed(lines: Optional[list[str]]) -> bool:
        joined = "\n".join(strip_ansi(l) for l in (lines or [])).lower()
        return bool(joined.strip()) and any(h in joined for h in EAT_SUCCESS_HINTS)

    @staticmethod
    def _drink_confirmed(lines: Optional[list[str]]) -> bool:
        joined = "\n".join(strip_ansi(l) for l in (lines or [])).lower()
        return bool(joined.strip()) and any(h in joined for h in DRINK_SUCCESS_HINTS)

    @staticmethod
    def _wake_or_stand_confirmed(lines: Optional[list[str]]) -> bool:
        cleaned = [strip_ansi(l).strip() for l in (lines or []) if strip_ansi(l).strip()]
        if not cleaned:
            return False
        joined = "\n".join(cleaned).lower()
        refusal = (
            "in your dreams",
            "too stunned",
            "hurt far too bad",
            "you can't",
            "you cannot",
            "huh?",
        )
        return not any(tok in joined for tok in refusal)

    @staticmethod
    def _move_lines_confirmed(lines: Optional[list[str]]) -> bool:
        cleaned = [strip_ansi(l).strip() for l in (lines or []) if strip_ansi(l).strip()]
        if not cleaned:
            return False
        joined = "\n".join(cleaned).lower()
        blocked = (
            "alas, you cannot go",
            "you can't go",
            "you cannot go",
            "not ready to go",
            "no exit",
            "is closed",
            "is locked",
            "in your dreams",
            "too exhausted",
            "you are fighting",
            "no way! you are fighting",
            "huh?",
        )
        return not any(tok in joined for tok in blocked)

    @staticmethod
    def _get_item_confirmed(lines: Optional[list[str]]) -> bool:
        for raw in (lines or []):
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            if GET_ITEM_RE.match(clean) or "you get " in clean.lower():
                return True
        return False

    async def _refresh_inventory_lines(self) -> list[str]:
        self._last_inventory_refresh_ok = False
        prior_snap = self.db.get_inventory_snapshot()
        try:
            res = await self.gate.send("inventory", cooldown_key="survival:inventory")
            if res.outcome == "ok" and res.lines:
                self._last_inventory_refresh_ok = True
                if self.is_false_empty_inventory_sync(res.lines, prior_snapshot=prior_snap):
                    return [str(it["name"]) for it in prior_snap if it.get("name")]
                return res.lines
        except FailedActionError:
            pass
        return []

    def _confirm_item_in_inventory(
        self, item_name_or_kw: str, inv_lines: list[str]
    ) -> bool:
        target = item_name_or_kw.strip().lower()
        if not target:
            return False
        for raw in inv_lines:
            low = strip_ansi(raw).strip().lower()
            if not low or low.startswith("you are carrying"):
                continue
            if BLIND_OUTPUT_RE.search(low):
                continue
            if "nothing." == low:
                return False
            if target in low or re.search(rf"\b{re.escape(target)}\b", low):
                return True
        return False

    async def _try_eat_from_inventory(
        self,
        keyword: str,
        item_name: str,
        inv_lines: list[str],
        commands_tried: list[str],
        source_label: str = "inventory",
        allow_blind_candidate: bool = False,
    ) -> tuple[bool, Optional[str]]:
        in_inv = (
            self._confirm_item_in_inventory(keyword, inv_lines)
            or self._confirm_item_in_inventory(item_name, inv_lines)
        )
        if not in_inv:
            inv_is_blind = any(BLIND_OUTPUT_RE.search(strip_ansi(l)) for l in inv_lines)
            if not (allow_blind_candidate or inv_is_blind):
                return False, "not_confirmed_in_inventory"

        cmd = f"eat {keyword}"
        cd_key = f"eat:{keyword.lower()}"
        if self.gate.is_on_cooldown(cd_key):
            return False, "cooldown_active"

        commands_tried.append(cmd)
        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return False, str(exc)

        if res.outcome != "ok":
            return False, res.failure_reason or res.outcome

        raw_joined = "\n".join(strip_ansi(l) for l in res.lines)
        self.record_stomach_text(raw_joined)
        joined = raw_joined.lower()
        if any(h in joined for h in EAT_FULLNESS_HINTS):
            return True, None
        # Verify eat returned a genuine consumption message (never accept empty output)
        if any(h in joined for h in EAT_SUCCESS_HINTS):
            self.learn_food_if_eaten(item_name, keyword, source=source_label)
            return True, None
        return False, f"unexpected_eat_response:{joined[:120]}"

    # ------------------------------------------------------------------
    # Light handling, sleep hazards/fever fallback & deity alignment guard
    # ------------------------------------------------------------------
    def count_spare_lights(self, inventory_lines: Optional[list[str]] = None) -> int:
        """Count unequipped light sources in carried inventory and carried bags."""
        total = 0
        seen: set[str] = set()
        inv_entries = (
            [{"name": strip_ansi(l).strip()} for l in inventory_lines if strip_ansi(l).strip()]
            if inventory_lines is not None
            else self.db.get_inventory_snapshot()
        )
        for it in inv_entries:
            nm = str(it.get("name") or "").strip()
            if not nm or nm.lower().startswith("you are carrying"):
                continue
            if LIGHT_ITEM_RE.search(nm):
                total += 1
                seen.add(nm.lower())
        bag_map = self.db.get_kv("carried_bag_contents", {}) or {}
        if isinstance(bag_map, dict):
            for b_data in bag_map.values():
                if not isinstance(b_data, dict):
                    continue
                for bit in b_data.get("items") or []:
                    bn = str(bit.get("name") or "").strip()
                    if bn and LIGHT_ITEM_RE.search(bn):
                        total += 1
                        seen.add(bn.lower())
        return total

    async def ensure_light_equipped(
        self,
        *,
        room_lines: Optional[list[str]] = None,
        inventory_lines: Optional[list[str]] = None,
        bag_contents: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Equip a carried or bagged light source when light slot is empty or room is pitch black.

        Never overwrites a lasting/permanent light (e.g. Eye of Hilorex, everburning)
        with a burnable torch/candle/lantern.
        """
        equipped = {g["slot"].lower(): g for g in self.db.get_equipped_gear()}
        cur_light = equipped.get("light")
        has_light_slot = cur_light is not None
        room_dark = bool(
            room_lines
            and any(DARK_ROOM_RE.search(strip_ansi(l)) for l in room_lines)
        )
        spare_count = self.count_spare_lights(inventory_lines)
        if has_light_slot:
            cur_light_name = str(cur_light.get("item_name") or "").strip()
            if cur_light_name and is_permanent_light_name(cur_light_name):
                self.db.set_kv("light_needed", False)
                return {
                    "has_light": True,
                    "action": "permanent_light_protected" if room_dark else "already_equipped",
                    "protected_item": cur_light_name,
                    "room_dark": room_dark,
                    "spare_lights": spare_count,
                    "spare_light_low": spare_count == 0,
                }
        if has_light_slot and not room_dark:
            self.db.set_kv("light_needed", False)
            return {
                "has_light": True,
                "action": "already_equipped",
                "spare_lights": spare_count,
                "spare_light_low": spare_count == 0,
            }

        inv = (
            [strip_ansi(l).strip() for l in inventory_lines if strip_ansi(l).strip()]
            if inventory_lines is not None
            else await self._refresh_inventory_lines()
        )
        # 1. Check direct inventory for light item (prefer permanent/lasting lights over burnables)
        inv_light_lines = [
            line
            for line in inv
            if not line.lower().startswith("you are carrying")
            and not BLIND_OUTPUT_RE.search(line)
            and LIGHT_ITEM_RE.search(line)
        ]
        inv_light_lines.sort(key=lambda nm: (1 if is_burnable_light_name(nm) else 0, nm.lower()))
        for line in inv_light_lines:
            if has_light_slot and is_burnable_light_name(line):
                cur_name = str((cur_light or {}).get("item_name") or "")
                if cur_name and not is_burnable_light_name(cur_name):
                    continue
            kw = self._derive_keyword(line)
            try:
                hres = await self.gate.send(f"hold {kw}", cooldown_key=f"survival:hold_light:{kw}")
            except FailedActionError:
                hres = None
            if hres and hres.outcome == "ok":
                self.db.upsert_equipped_gear(
                    slot="light",
                    item_key=None,
                    item_name=line,
                    keyword=kw,
                    score=2.0 if is_permanent_light_name(line) else 1.0,
                )
                self.db.set_kv("light_needed", False)
                rem_spares = max(0, self.count_spare_lights() - 1)
                return {
                    "has_light": True,
                    "action": "equipped_from_inventory",
                    "item_name": line,
                    "keyword": kw,
                    "permanent_light": is_permanent_light_name(line),
                    "spare_lights": rem_spares,
                    "spare_light_low": rem_spares == 0,
                }

        # 2. Check carried bags (works even when pitch black/blind; prefer non-burnable lights)
        bag_map = bag_contents if bag_contents is not None else (self.db.get_kv("carried_bag_contents", {}) or {})
        bag_candidates: list[tuple[int, str, str, str]] = []
        if isinstance(bag_map, dict):
            for b_kw, b_data in bag_map.items():
                if not isinstance(b_data, dict):
                    continue
                for bit in b_data.get("items") or []:
                    bname = str(bit.get("name") or "").strip()
                    if not bname or not LIGHT_ITEM_RE.search(bname):
                        continue
                    lkw = str(bit.get("keyword") or self._derive_keyword(bname)).strip()
                    bag_candidates.append((1 if is_burnable_light_name(bname) else 0, b_kw, bname, lkw))
        bag_candidates.sort(key=lambda x: (x[0], x[2].lower()))
        for _burn_flag, b_kw, bname, lkw in bag_candidates:
            try:
                gres = await self.gate.send(
                    f"get {lkw} {b_kw}",
                    cooldown_key=f"survival:get_bag_light:{b_kw}:{lkw}",
                    respect_cooldown=False,
                )
                if gres.outcome != "ok":
                    continue
                hres = await self.gate.send(
                    f"hold {lkw}",
                    cooldown_key=f"survival:hold_light:{lkw}",
                    respect_cooldown=False,
                )
            except FailedActionError:
                continue
            if hres.outcome == "ok":
                self.db.upsert_equipped_gear(
                    slot="light",
                    item_key=None,
                    item_name=bname,
                    keyword=lkw,
                    score=2.0 if is_permanent_light_name(bname) else 1.0,
                )
                self.db.set_kv("light_needed", False)
                return {
                    "has_light": True,
                    "action": "equipped_from_bag",
                    "bag_keyword": b_kw,
                    "item_name": bname,
                    "keyword": lkw,
                    "permanent_light": is_permanent_light_name(bname),
                    "spare_lights": max(0, spare_count - 1),
                    "spare_light_low": spare_count <= 1,
                }

        if not has_light_slot or room_dark:
            self.db.set_kv("light_needed", True)
        return {
            "has_light": has_light_slot,
            "action": "no_light_available",
            "light_needed": True,
            "spare_lights": spare_count,
            "spare_light_low": spare_count == 0,
        }

    async def handle_sleep_hazard_line(self, line: str) -> dict[str, Any]:
        """Wake immediately on sleep hazards (poison/drowning/burning) or record fever sleep refusal."""
        clean = strip_ansi(line or "").strip()
        if not clean:
            return {"hazard": False, "fever": False}

        if SLEEP_HAZARD_RE.search(clean):
            st = self.db.get_character_state()
            woke = False
            if str(st.get("position") or "").lower() == "sleeping" or "sleep" in clean.lower():
                try:
                    wres = await self.gate.send("wake", cooldown_key="survival:hazard_wake", respect_cooldown=False)
                    sres = await self.gate.send("stand", cooldown_key="survival:hazard_stand", respect_cooldown=False)
                    wake_ok = wres.outcome == "ok" and self._wake_or_stand_confirmed(wres.lines)
                    stand_ok = sres.outcome == "ok" and self._wake_or_stand_confirmed(sres.lines)
                    if wake_ok and stand_ok:
                        self.db.update_character_vitals(position="standing")
                        woke = True
                except FailedActionError:
                    pass
            self.db.upsert_process_lesson(
                domain="survival",
                scope="sleep_hazard",
                lesson_key="sleep_hazard_wake",
                trigger_condition="hazard_damage_while_sleeping",
                action={"type": "wake_and_stand", "line": clean[:120]},
                regressions_delta=1,
            )
            return {"hazard": True, "fever": False, "woke": woke, "line": clean}

        if SLEEP_FEVER_RE.search(clean):
            now_u = self._now_utc()
            self.db.set_kv("sleep_blocked_by_fever", True)
            self.db.set_kv("sleep_blocked_by_fever_until", now_u + FEVER_TTL_SEC)
            self.db.upsert_process_lesson(
                domain="survival",
                scope="sleep_fever",
                lesson_key="fever_sleep_fallback",
                trigger_condition="cannot_sleep_due_to_fever",
                action={"type": "fallback_to_rest", "line": clean[:120], "ttl_sec": FEVER_TTL_SEC},
                wins_delta=1,
            )
            return {
                "hazard": False,
                "fever": True,
                "fallback_command": "rest",
                "fever_until_utc": now_u + FEVER_TTL_SEC,
                "line": clean,
            }

        return {"hazard": False, "fever": False}

    def clear_sleep_fever_block(self) -> None:
        """Clear temporary fever sleep-block flags (e.g. on level-up, death, or TTL expiry)."""
        self.db.set_kv("sleep_blocked_by_fever", False)
        self.db.set_kv("sleep_blocked_by_fever_until", None)

    def _is_sleep_blocked_by_fever(self) -> bool:
        if not bool(self.db.get_kv("sleep_blocked_by_fever")):
            return False
        now_u = self._now_utc()
        raw_until = self.db.get_kv("sleep_blocked_by_fever_until")
        if raw_until is not None:
            try:
                until_u = float(raw_until)
                if until_u < 1_000_000_000.0 or now_u >= until_u:
                    self.clear_sleep_fever_block()
                    return False
            except (TypeError, ValueError):
                self.clear_sleep_fever_block()
                return False
        return True

    def is_stun_hold_active(self) -> bool:
        """Return True during the 12s post-stun hold window (cartobot STUN_HOLD_SEC)."""
        until = self.db.get_kv("stun_hold_until_utc")
        if until is None:
            return False
        try:
            if self._now_utc() < float(until):
                return True
        except (TypeError, ValueError):
            pass
        self.db.set_kv("stun_hold_until_utc", None)
        return False

    def is_wet_room(
        self,
        room_key: Optional[str] = None,
        room_lines: Optional[list[str]] = None,
    ) -> bool:
        """Return True when room is a Cartobot WET_ROOM or carries underwater/drowning hazard."""
        texts: list[str] = []
        rk = room_key or self.db.get_character_state().get("room_key")
        if rk:
            rm = self.db.get_room(rk)
            if rm:
                for col in ("title", "description", "danger_reason", "raw_ansi_look"):
                    if rm.get(col):
                        texts.append(str(rm[col]))
        if room_lines:
            texts.extend(strip_ansi(str(l)) for l in room_lines if l)
        blob = "\n".join(texts)
        if not blob.strip():
            return False
        if WET_ROOM_RE.search(blob):
            return True
        low = blob.lower()
        return any(pat.lower() in low for pat in WET_ROOM_PATTERNS)

    async def _evacuate_wet_room_for_rest(
        self,
        *,
        mapper: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Move out of a wet/drowning room to the nearest safe dry adjacent/nearby room before rest/sleep."""
        st = self.db.get_character_state()
        cur_rk = st.get("room_key")
        if not self.is_wet_room(cur_rk):
            return {"was_wet": False, "moved": False, "room_key": cur_rk}
        if not cur_rk:
            return {"was_wet": True, "moved": False, "room_key": None}

        eff_mapper = mapper or self.mapper
        # Try direct verified dry non-dangerous exit first
        for ex in self.db.get_room_exits(cur_rk):
            if ex.get("is_locked") or ex.get("blocked_reason"):
                continue
            nxt_rk = ex.get("to_room_key")
            if not nxt_rk:
                continue
            rm_to = self.db.get_room(nxt_rk)
            if not rm_to or rm_to.get("dangerous") or rm_to.get("aggro_on_entry"):
                continue
            if self.is_wet_room(nxt_rk):
                continue
            direction = str(ex["direction"])
            ok_m = False
            moved_rk = cur_rk
            if eff_mapper is not None and hasattr(eff_mapper, "step_move"):
                ok_m, moved_rk = await eff_mapper.step_move(direction, expected_to_key=nxt_rk)
            else:
                try:
                    mres = await self.gate.send(direction, cooldown_key=f"survival:dry_move:{direction}")
                    ok_m = mres.outcome == "ok" and self._move_lines_confirmed(mres.lines)
                    if ok_m:
                        self.db.update_character_vitals(
                            room_key=nxt_rk,
                            room_vnum=rm_to.get("vnum"),
                            room_title=rm_to.get("title"),
                            room_area=rm_to.get("area"),
                        )
                        moved_rk = nxt_rk
                except FailedActionError:
                    ok_m = False
            if ok_m and moved_rk and not self.is_wet_room(moved_rk):
                return {"was_wet": True, "moved": True, "direction": direction, "room_key": moved_rk}
        return {"was_wet": True, "moved": False, "room_key": cur_rk}

    async def rest_or_sleep_safe(
        self,
        *,
        prefer_sleep: bool = True,
        mapper: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Sleep when safe & allowed, evacuating wet rooms, honoring stun hold, fever TTL, and waking on hazard."""
        if self.is_stun_hold_active():
            return {"command": None, "mode": "stun_hold", "stun_blocked": True, "lines": []}

        evac = await self._evacuate_wet_room_for_rest(mapper=mapper)
        still_wet = bool(evac.get("was_wet") and not evac.get("moved"))
        if still_wet:
            # Never sleep in a wet/drowning room if we could not evacuate to dry ground
            return {
                "command": None,
                "mode": "wet_room_blocked",
                "wet_blocked": True,
                "moved_from_wet": False,
                "lines": [],
            }

        if prefer_sleep and not self._is_sleep_blocked_by_fever():
            try:
                sres = await self.gate.send("sleep", cooldown_key="survival:safe_sleep", respect_cooldown=False)
                lines = sres.lines or []
                for raw in lines:
                    h = await self.handle_sleep_hazard_line(raw)
                    if h.get("hazard"):
                        return {"command": "wake", "mode": "standing", "hazard_triggered": True, "lines": lines}
                    if h.get("fever"):
                        rres = await self.gate.send("rest", cooldown_key="survival:fever_rest", respect_cooldown=False)
                        return {"command": "rest", "mode": "resting", "fever_fallback": True, "lines": rres.lines}
                if sres.outcome == "ok":
                    self.db.update_character_vitals(position="sleeping")
                    return {
                        "command": "sleep",
                        "mode": "sleeping",
                        "fever_fallback": False,
                        "moved_from_wet": bool(evac.get("moved")),
                        "lines": lines,
                    }
            except FailedActionError:
                pass

        try:
            rres = await self.gate.send("rest", cooldown_key="survival:safe_rest", respect_cooldown=False)
            if rres.outcome == "ok":
                self.db.update_character_vitals(position="resting")
            return {
                "command": "rest",
                "mode": "resting",
                "fever_fallback": False,
                "moved_from_wet": bool(evac.get("moved")),
                "lines": rres.lines,
            }
        except FailedActionError as exc:
            return {"command": "rest", "mode": "error", "reason": str(exc), "lines": []}

    async def retry_fumble(
        self,
        cmd: str,
        *,
        cooldown_key: str,
        max_attempts: int = 4,
    ) -> GateResult:
        """Retry an inventory/hold/wield command on fumble or sleep-interrupted dream message."""
        last_res: Optional[GateResult] = None
        for idx in range(max(1, int(max_attempts))):
            res = await self.gate.send(
                cmd,
                cooldown_key=f"{cooldown_key}:fumble_{idx}" if idx > 0 else cooldown_key,
                respect_cooldown=(idx == 0),
            )
            last_res = res
            joined = "\n".join(strip_ansi(l) for l in (res.lines or []))
            if "in your dreams" in joined.lower():
                try:
                    await self.gate.send("wake", cooldown_key="survival:fumble_wake", respect_cooldown=False)
                    await self.gate.send("stand", cooldown_key="survival:fumble_stand", respect_cooldown=False)
                except FailedActionError:
                    break
                continue
            if FUMBLE_RE.search(joined):
                continue
            return res
        assert last_res is not None
        return last_res

    async def tend_mind(
        self,
        *,
        mapper: Optional[Any] = None,
        max_cycles: int = 3,
    ) -> dict[str, Any]:
        """Recover mental_state (Conflicted/Scattered/etc.) safely in a nearby safe haven."""
        now_u = self._now_utc()
        st = self.db.get_character_state()
        raw_ms = st.get("mental_state")
        if raw_ms is None:
            return {"tended": False, "reason": "mental_state_unknown"}
        ms_val = int(raw_ms)
        if abs(ms_val) < MIND_DRIFT_THRESHOLD:
            self.db.set_kv("tend_mind_start_utc", None)
            return {"tended": False, "mental_state": ms_val, "reason": "mental_state_healthy"}

        rt_until = self.db.get_kv("race_trouble_until")
        if rt_until is not None:
            try:
                rt_f = float(rt_until)
                if rt_f >= 1_000_000_000.0 and now_u < rt_f and int(st.get("alignment") or 0) > 0:
                    return {
                        "tended": False,
                        "mental_state": ms_val,
                        "reason": "race_trouble_active_positive_align",
                    }
            except (TypeError, ValueError):
                pass

        backoff_until = self.db.get_kv("tend_mind_backoff_until")
        if backoff_until is not None:
            try:
                if now_u < float(backoff_until):
                    return {"tended": False, "mental_state": ms_val, "reason": "tend_mind_backoff"}
            except (TypeError, ValueError):
                pass

        start_utc = self.db.get_kv("tend_mind_start_utc")
        if start_utc is None:
            self.db.set_kv("tend_mind_start_utc", now_u)
            start_utc = now_u
        elif (now_u - float(start_utc)) >= 7200.0:
            self.db.set_kv("tend_mind_backoff_until", now_u + 3600.0)
            self.db.set_kv("tend_mind_start_utc", None)
            return {"tended": False, "mental_state": ms_val, "reason": "tend_mind_stall_backoff"}

        # Periodic food/water check while tending mind (900s interval)
        last_resup = self.db.get_kv("last_tend_mind_resupply_utc")
        if last_resup is None or (now_u - float(last_resup)) >= 900.0:
            self.db.set_kv("last_tend_mind_resupply_utc", now_u)
            try:
                await self.satisfy_hunger(allow_remote_resupply=False)
                await self.satisfy_thirst(allow_remote_resupply=False)
            except Exception:
                pass

        # Route to a nearby safe haven (<= 10 steps) if not already at one
        eff_mapper = mapper or self.mapper
        cur_rk = st.get("room_key")
        cur_room = self.db.get_room(cur_rk) if cur_rk else None
        if cur_rk and not (cur_room and cur_room.get("is_quest_hub")):
            char_lvl = self._char_level_for_path(st)
            haven_rows = self.db.conn.execute(
                "SELECT room_key FROM rooms WHERE is_quest_hub = 1 AND dangerous = 0 AND aggro_on_entry = 0"
            ).fetchall()
            best_path: Optional[list[tuple[str, str]]] = None
            for hr in haven_rows:
                p = find_shortest_path(
                    self.db,
                    str(cur_rk),
                    str(hr["room_key"]),
                    avoid_dangerous=True,
                    char_level=char_lvl,
                    now_utc=now_u,
                )
                if p and len(p) <= 10 and (best_path is None or len(p) < len(best_path)):
                    best_path = p
            if best_path and eff_mapper is not None and hasattr(eff_mapper, "step_move"):
                for d, nxt in best_path:
                    await eff_mapper.step_move(d, expected_to_key=nxt)

        cycles_run = 0
        recovered = False
        for _ in range(max(1, int(max_cycles))):
            cycles_run += 1
            rs = await self.rest_or_sleep_safe(prefer_sleep=True)
            if rs.get("stun_blocked"):
                break
            poll_now = self._now_utc()
            last_score = self.db.get_kv("last_tend_mind_score_utc")
            if last_score is None or (poll_now - float(last_score)) >= 180.0:
                self.db.set_kv("last_tend_mind_score_utc", poll_now)
                try:
                    sres = await self.gate.send("score", cooldown_key="survival:tend_mind_score", respect_cooldown=False)
                    if self.supplies is not None and hasattr(self.supplies, "parse_score_stats") and sres.lines:
                        self.supplies.parse_score_stats(sres.lines)
                except FailedActionError:
                    pass
            cur_ms = self.db.get_character_state().get("mental_state")
            if cur_ms is not None:
                ms_val = int(cur_ms)
                if abs(ms_val) <= MIND_RECOVERED_THRESHOLD:
                    recovered = True
                    break

        if recovered:
            self.db.set_kv("tend_mind_start_utc", None)
            try:
                pos_now = str(self.db.get_character_state().get("position") or "").lower()
                wake_ok = True
                if pos_now == "sleeping":
                    wres = await self.gate.send("wake", cooldown_key="survival:tend_mind_wake", respect_cooldown=False)
                    wake_ok = wres.outcome == "ok" and self._wake_or_stand_confirmed(wres.lines)
                if wake_ok and pos_now in ("sleeping", "resting", "sitting"):
                    sres = await self.gate.send("stand", cooldown_key="survival:tend_mind_stand", respect_cooldown=False)
                    if sres.outcome == "ok" and self._wake_or_stand_confirmed(sres.lines):
                        self.db.update_character_vitals(position="standing")
            except FailedActionError:
                pass

        return {
            "tended": True,
            "recovered": recovered,
            "mental_state": ms_val,
            "cycles": cycles_run,
            "reason": "recovered" if recovered else "in_progress",
        }

    def check_deity_alignment_guard(
        self,
        *,
        target_alignment_shift: Optional[int] = None,
    ) -> dict[str, Any]:
        """Monitor deity/favor against alignment to warn or block alignment-hostile actions."""
        base_ok, base_why = self.check_alignment_in_range()
        st = self.db.get_character_state()
        deity = str(st.get("deity") or "").strip()
        favor = st.get("favor")
        align = st.get("alignment")
        if not deity:
            return {
                "ok": base_ok,
                "warning": not base_ok,
                "block_action": not base_ok,
                "deity": None,
                "favor": favor,
                "alignment": align,
                "reason": base_why,
            }

        align_int = int(align) if align is not None else None
        favor_int = int(favor) if favor is not None else None
        projected = (align_int + int(target_alignment_shift)) if (align_int is not None and target_alignment_shift is not None) else align_int

        # Check explicit deity rule in alignment_rules if learned
        d_row = self.db.conn.execute(
            "SELECT min_align, max_align FROM alignment_rules WHERE scope_type = 'deity' AND LOWER(scope_name) = LOWER(?)",
            (deity,),
        ).fetchone()
        if d_row and projected is not None:
            lo, hi = d_row["min_align"], d_row["max_align"]
            if lo is not None and projected < int(lo):
                return {
                    "ok": False,
                    "warning": True,
                    "block_action": True,
                    "deity": deity,
                    "favor": favor_int,
                    "alignment": align_int,
                    "reason": f"deity:{deity} alignment {projected} < min {lo}",
                }
            if hi is not None and projected > int(hi):
                return {
                    "ok": False,
                    "warning": True,
                    "block_action": True,
                    "deity": deity,
                    "favor": favor_int,
                    "alignment": align_int,
                    "reason": f"deity:{deity} alignment {projected} > max {hi}",
                }

        # Check low/negative favor warning + opposing polarity guard
        if favor_int is not None and favor_int < 0:
            return {
                "ok": False,
                "warning": True,
                "block_action": True,
                "deity": deity,
                "favor": favor_int,
                "alignment": align_int,
                "reason": f"deity_favor_negative:{deity}:{favor_int}",
            }
        if favor_int is not None and favor_int <= 50 and target_alignment_shift is not None and align_int is not None:
            if (align_int >= 350 and target_alignment_shift < 0) or (align_int <= -350 and target_alignment_shift > 0):
                return {
                    "ok": False,
                    "warning": True,
                    "block_action": True,
                    "deity": deity,
                    "favor": favor_int,
                    "alignment": align_int,
                    "reason": f"low_favor_alignment_drift_risk:{deity}:favor={favor_int}",
                }

        return {
            "ok": base_ok,
            "warning": (not base_ok) or (favor_int is not None and favor_int <= 50),
            "block_action": not base_ok,
            "deity": deity,
            "favor": favor_int,
            "alignment": align_int,
            "reason": base_why,
        }

    @staticmethod
    def favor_score_to_rank(favor_score: Optional[int]) -> Optional[tuple[int, str]]:
        """Map numeric favor (-2500..+2500) to the closest DoD FAVOR_RANKS entry."""
        if favor_score is None:
            return None
        val = max(-2500, min(2500, int(favor_score)))
        n = max(1, len(FAVOR_RANKS) - 1)
        idx = int(round(((val + 2500) / 5000.0) * n))
        idx = max(0, min(n, idx))
        return idx, FAVOR_RANKS[idx]

    def evaluate_favor_hysteresis(
        self,
        *,
        favor_floor: str = "tolerated",
        favor_target: str = "liked",
    ) -> dict[str, Any]:
        """Cartobot favor hysteresis: trigger recovery below favor_floor until reaching favor_target."""
        st = self.db.get_character_state()
        deity = str(st.get("deity") or "").strip()
        favor_raw = st.get("favor")
        if not deity or favor_raw is None:
            self.db.set_kv("favor_farming", False)
            return {
                "needs_favor_recovery": False,
                "deity": deity or None,
                "favor": favor_raw,
                "rank": None,
                "floor": favor_floor,
                "target": favor_target,
                "race_trouble_active": False,
            }
        favor_int = int(favor_raw)
        rank_info = self.favor_score_to_rank(favor_int)
        rank_idx, rank_name = rank_info if rank_info is not None else (0, "unknown")
        floor_idx = FAVOR_RANKS.index(favor_floor) if favor_floor in FAVOR_RANKS else FAVOR_RANKS.index("tolerated")
        target_idx = FAVOR_RANKS.index(favor_target) if favor_target in FAVOR_RANKS else FAVOR_RANKS.index("liked")

        rt_until = _valid_utc_epoch(self.db.get_kv("race_trouble_until"))
        race_trouble_active = bool(
            (rt_until is not None and self._now_utc() < rt_until)
            or (self.db.get_kv("race_trouble_until") is None and self.db.get_kv("race_trouble_active"))
        )
        if race_trouble_active:
            # Fix alignment first rather than draining favor on sacrifices while race-troubled
            return {
                "needs_favor_recovery": False,
                "deity": deity,
                "favor": favor_int,
                "rank": rank_name,
                "floor": favor_floor,
                "target": favor_target,
                "race_trouble_active": True,
                "reason": "suppressed_by_race_trouble",
            }

        farming = bool(self.db.get_kv("favor_farming", False))
        if rank_idx >= target_idx:
            farming = False
        elif rank_idx < floor_idx:
            farming = True
        self.db.set_kv("favor_farming", farming)
        return {
            "needs_favor_recovery": farming,
            "deity": deity,
            "favor": favor_int,
            "rank": rank_name,
            "rank_index": rank_idx,
            "floor": favor_floor,
            "target": favor_target,
            "race_trouble_active": False,
        }

    def check_alignment_drift_safety(
        self,
        *,
        mob_alignment: Optional[str] = None,
        estimated_shift: Optional[int] = None,
        align_soft: int = 150,
        align_max: int = 220,
    ) -> tuple[bool, Optional[str]]:
        """Cartobot soft/max alignment drift guard for race-trouble / deity-bound characters."""
        ok_now, why_now = self.check_alignment_in_range()
        if not ok_now:
            return False, why_now
        st = self.db.get_character_state()
        align_raw = st.get("alignment")
        if align_raw is None:
            return True, None
        align_int = int(align_raw)

        # Determine if character has an active upper-alignment ceiling (e.g. race trouble or deity/race/class cap)
        rt_until = _valid_utc_epoch(self.db.get_kv("race_trouble_until"))
        race_trouble_active = bool(
            (rt_until is not None and self._now_utc() < rt_until)
            or (self.db.get_kv("race_trouble_until") is None and self.db.get_kv("race_trouble_active"))
        )
        max_bound: Optional[int] = None
        min_bound: Optional[int] = None
        for scope_type, scope_name in (
            ("class", st.get("class_name")),
            ("race", st.get("race")),
            ("deity", st.get("deity")),
        ):
            if not scope_name:
                continue
            rule = self.db.conn.execute(
                "SELECT min_align, max_align FROM alignment_rules WHERE scope_type = ? AND LOWER(scope_name) = LOWER(?)",
                (scope_type, scope_name),
            ).fetchone()
            if rule:
                if rule["min_align"] is not None:
                    min_bound = max(min_bound, int(rule["min_align"])) if min_bound is not None else int(rule["min_align"])
                if rule["max_align"] is not None:
                    max_bound = min(max_bound, int(rule["max_align"])) if max_bound is not None else int(rule["max_align"])

        has_upper_risk = race_trouble_active or (max_bound is not None and max_bound <= 350)
        has_lower_risk = (min_bound is not None and min_bound >= -350)

        mob_low = str(mob_alignment or "").strip().lower()
        shift = estimated_shift
        if shift is None and mob_low:
            if any(w in mob_low for w in ("evil", "satanic", "demonic", "wicked", "vile", "cruel")):
                shift = 125 if abs(align_int) < 350 else 25
            elif any(w in mob_low for w in ("good", "angelic", "saintly", "devout", "noble", "righteous")):
                shift = -125 if abs(align_int) < 350 else -25
            elif "neutral" in mob_low:
                shift = 0

        if has_upper_risk:
            eff_max = min(align_max, max_bound) if max_bound is not None else align_max
            eff_soft = min(align_soft, eff_max)
            if shift is not None and shift > 0:
                if align_int >= eff_soft or (align_int + shift) > eff_max:
                    return False, f"alignment_soft_max_upper_guard:align={align_int}+shift={shift}>{eff_max}"
            elif shift is None and align_int >= eff_soft and align_int < 1000:
                return False, f"alignment_soft_unknown_mob_guard:align={align_int}>={eff_soft}"

        if has_lower_risk:
            eff_min = max(-align_max, min_bound) if min_bound is not None else -align_max
            eff_soft_neg = max(-align_soft, eff_min)
            if shift is not None and shift < 0:
                if align_int <= eff_soft_neg or (align_int + shift) < eff_min:
                    return False, f"alignment_soft_min_lower_guard:align={align_int}+shift={shift}<{eff_min}"

        return True, None

    async def attempt_eat_command(
        self,
        keyword: str,
        item_name: Optional[str] = None,
        inv_lines: Optional[list[str]] = None,
    ) -> GateResult:
        """Direct helper routed through CommandGate that verifies failure/success and auto-learns food."""
        kw = keyword.strip().lower()
        if inv_lines is not None and not (
            self._confirm_item_in_inventory(kw, inv_lines)
            or (item_name and self._confirm_item_in_inventory(item_name, inv_lines))
        ):
            raise FailedActionError(f"failed_action: '{kw}' not confirmed in inventory")

        cmd = f"eat {kw}"
        res = await self.gate.send(cmd, cooldown_key=f"eat:{kw}")
        if res.outcome != "ok" or not self._eat_confirmed(res.lines):
            self.gate.record_failure(cmd, "eat_unconfirmed", cooldown_key=f"eat:{kw}")
            raise FailedActionError(f"failed_action: eat not confirmed for '{kw}'")
        joined = "\n".join(strip_ansi(l) for l in (res.lines or [])).lower()
        if not any(h in joined for h in EAT_FULLNESS_HINTS):
            self.learn_food_if_eaten(item_name or kw, kw, source="auto_learned")
        return res

    async def eat_blind(
        self,
        *,
        commands_tried: Optional[list[str]] = None,
    ) -> SurvivalResult:
        """Probe common edible keywords blindly (including bag pull + excess stow) with 10m skip cooldown."""
        tried = commands_tried if commands_tried is not None else []
        now_u = self._now_utc()
        raw_skip = self.db.get_kv("blind_food_skip_until") or {}
        skip_map: dict[str, float] = {}
        if isinstance(raw_skip, dict):
            for k, v in raw_skip.items():
                try:
                    if float(v) > now_u:
                        skip_map[str(k).lower()] = float(v)
                except (TypeError, ValueError):
                    continue

        bag_map = self.db.get_kv("carried_bag_contents", {}) or {}
        bag_kws: list[str] = [str(bk) for bk in bag_map.keys() if bk] if isinstance(bag_map, dict) else []
        if not bag_kws:
            bag_kws = ["pack", "bag", "sack"]

        for kw in BLIND_FOODS:
            if kw in skip_map:
                continue
            eat_cmd = f"eat {kw}"
            tried.append(eat_cmd)
            try:
                eres = await self.gate.send(eat_cmd, cooldown_key=f"eat_blind:{kw}", respect_cooldown=False)
            except FailedActionError:
                skip_map[kw] = now_u + BLIND_FOOD_SKIP_SEC
                continue
            joined = "\n".join(strip_ansi(l) for l in (eres.lines or [])).lower()
            if any(h in joined for h in EAT_SUCCESS_HINTS):
                skip_map.pop(kw, None)
                self.db.set_kv("blind_food_skip_until", skip_map)
                self.learn_food_if_eaten(kw, kw, source="blind_eat")
                return SurvivalResult(
                    satisfied=True,
                    source_used="blind_inventory",
                    commands_tried=tried,
                    item_used=kw,
                )

            missing_direct = (
                not joined.strip()
                or "do not have that" in joined
                or "don't have that" in joined
                or "aren't carrying" in joined
                or "not carrying" in joined
            )
            if missing_direct:
                pulled_ok = False
                for bkw in bag_kws:
                    get_cmd = f"get {kw} {bkw}"
                    tried.append(get_cmd)
                    try:
                        gres = await self.gate.send(
                            get_cmd,
                            cooldown_key=f"eat_blind:get:{bkw}:{kw}",
                            respect_cooldown=False,
                        )
                    except FailedActionError:
                        continue
                    g_joined = "\n".join(strip_ansi(l) for l in (gres.lines or [])).lower()
                    if gres.outcome == "ok" and g_joined.strip() and not any(
                        m in g_joined
                        for m in (
                            "not in",
                            "isn't one",
                            "is not one",
                            "there is no",
                            "don't see",
                            "do not see",
                            "don't have",
                            "do not have",
                            "aren't carrying",
                            "nothing like that",
                        )
                    ):
                        pulled_ok = True
                        tried.append(eat_cmd)
                        try:
                            eres2 = await self.gate.send(
                                eat_cmd,
                                cooldown_key=f"eat_blind:after_get:{kw}",
                                respect_cooldown=False,
                            )
                            j2 = "\n".join(strip_ansi(l) for l in (eres2.lines or [])).lower()
                            if any(h in j2 for h in EAT_SUCCESS_HINTS):
                                skip_map.pop(kw, None)
                                self.db.set_kv("blind_food_skip_until", skip_map)
                                self.learn_food_if_eaten(kw, kw, source="blind_bag")
                                return SurvivalResult(
                                    satisfied=True,
                                    source_used="blind_bag",
                                    commands_tried=tried,
                                    item_used=kw,
                                )
                        except FailedActionError:
                            pass
                        # Stow excess back if pulled while full or uneaten
                        try:
                            await self.gate.send(
                                f"put {kw} {bkw}",
                                cooldown_key=f"eat_blind:stow:{bkw}:{kw}",
                                respect_cooldown=False,
                            )
                        except FailedActionError:
                            pass
                        break
                skip_map[kw] = now_u + BLIND_FOOD_SKIP_SEC
            else:
                skip_map[kw] = now_u + BLIND_FOOD_SKIP_SEC

        self.db.set_kv("blind_food_skip_until", skip_map)
        return SurvivalResult(
            satisfied=False,
            source_used=None,
            commands_tried=tried,
            reason="blind_food_exhausted",
        )

    # ------------------------------------------------------------------
    # Ordered food planner
    # ------------------------------------------------------------------
    def _has_hilorex_copper_or_unobserved(self) -> bool:
        """Cartobot: Hilorex charges 1 cp; skip if confirmed broke (currency_breakdown/corpse active and 0 cp)."""
        st = self.db.get_character_state()
        copper = int(st.get("total_copper") or 0)
        gold = int(st.get("gold") or 0)
        if copper >= 1 or gold >= 1:
            return True
        if self.db.get_kv("currency_breakdown") is not None:
            return False
        corpse = self.db.get_kv("corpse_recovery")
        if isinstance(corpse, dict) and corpse.get("active"):
            return False
        return True

    async def _verify_live_shop_offer(
        self,
        room_key: Optional[str],
        item_name: str,
    ) -> Optional[dict[str, Any]]:
        """Refresh the current room's live seller list; cached rows never authorize a buy."""
        if not room_key or not item_name:
            return None
        state = self.db.get_character_state()
        if str(state.get("room_key") or "") != str(room_key):
            return None
        try:
            result = await self.gate.send("list", cooldown_key=f"survival:live_shop_list:{room_key}")
        except FailedActionError:
            return None
        if result.outcome != "ok" or not result.lines:
            return None
        # The room may have changed while the list command was in flight.
        state_after = self.db.get_character_state()
        if str(state_after.get("room_key") or "") != str(room_key):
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
                return {"item_name": str(row.get("item_name") or item_name), "price": price, "currency": currency}
        return None

    def _local_affordable_food_offers(self, room_key: Optional[str]) -> list[dict[str, Any]]:
        """Find affordable food offers (<= FOOD_SPEND=12 cp) in current room or safe 1-step adjacent shop."""
        if not room_key:
            return []
        st = self.db.get_character_state()
        eff_copper = max(int(st.get("total_copper") or 0), int(st.get("gold") or 0) * 100)
        if eff_copper <= 0:
            return []

        known_foods = {f["name"].lower(): f["eat_keyword"] for f in self.db.get_food_items()}
        food_pat = re.compile(
            r"\b(?:bread|loaf|ration|steak|meat|apple|pear|herring|mushroom|berry|pie|cheese|pastry|cake|jerky|carrot|food)\b",
            re.IGNORECASE,
        )

        # Candidate rooms: current room (dist 0) + safe verified 1-step neighbors (dist 1)
        room_hops: list[tuple[int, Optional[str], str]] = [(0, None, room_key)]
        for ex in self.db.get_room_exits(room_key):
            if ex.get("is_locked") or ex.get("blocked_reason") or not ex.get("to_room_key"):
                continue
            rm_to = self.db.get_room(ex["to_room_key"])
            if rm_to and not rm_to.get("dangerous") and not rm_to.get("aggro_on_entry"):
                room_hops.append((1, str(ex["direction"]), str(ex["to_room_key"])))

        offers: list[dict[str, Any]] = []
        for dist, step_dir, rkey in room_hops:
            rows = self.db.conn.execute(
                """
                SELECT si.item_name, si.price, si.currency
                FROM shop_items si
                JOIN shops s ON s.shop_key = si.shop_key
                WHERE s.room_key = ?
                ORDER BY si.price ASC
                """,
                (rkey,),
            ).fetchall()
            for r in rows:
                iname = str(r["item_name"] or "")
                low_i = iname.lower()
                matched_kw = next((kw for fn, kw in known_foods.items() if fn in low_i), None)
                if not (matched_kw or food_pat.search(low_i)):
                    continue
                price_raw = int(r["price"] or 0)
                cur_unit = str(r["currency"] or "gold").lower()
                price_cp = normalize_currency_to_copper(price_raw, cur_unit)
                if price_cp <= 0 or price_cp > FOOD_SPEND or eff_copper < price_cp:
                    continue
                offers.append(
                    {
                        "dist": dist,
                        "step_dir": step_dir,
                        "room_key": rkey,
                        "item_name": iname,
                        "keyword": matched_kw or self._derive_keyword(iname),
                        "price": price_raw,
                        "currency": cur_unit,
                        "price_copper": price_cp,
                    }
                )
        offers.sort(key=lambda o: (o["dist"], o["price_copper"], o["item_name"]))
        return offers

    async def satisfy_hunger(
        self,
        *,
        inventory_lines: Optional[list[str]] = None,
        room_lines: Optional[list[str]] = None,
        extra_eat_candidates: Optional[list[tuple[str, str]]] = None,
        allow_remote_resupply: bool = True,
        mapper: Optional[Any] = None,
    ) -> SurvivalResult:
        """Satisfy hunger in strict priority order:
        1. Carried inventory food (matched against food_items)
        2. Safe floor food (room lines excluding NPC presence/speech lines)
        3. Ask Avatar of Hilorex when present & >=1c
        4. Cast 'create food' only when class, level, practice, MinPos/style and mana permit
        5. Nearby/local affordable shop food (capped at FOOD_SPEND=12 cp per stop, via buy_exact)
        6. Cook a dropped body part
        7. Safe remote resupply route
        """
        commands_tried: list[str] = []
        inv = list(inventory_lines) if inventory_lines is not None else await self._refresh_inventory_lines()
        room = list(room_lines) if room_lines is not None else self._current_room_lines_from_db()

        # 1. Inventory food (falls back to snapshot/candidates safely when blinded)
        inv_is_blind = any(BLIND_OUTPUT_RE.search(strip_ansi(l)) for l in inv)
        if inv_is_blind:
            snap_names = [str(it["name"]) for it in self.db.get_inventory_snapshot() if it.get("name")]
            inv = inv + snap_names
        inv_matches = self.match_foods_in_lines(inv, exclude_npc_speech=False)
        cand_keywords: set[str] = set()
        for cand_name, cand_kw in extra_eat_candidates or []:
            if NON_FOOD_SCROLL_POTION_RE.search(cand_name) or NON_FOOD_SCROLL_POTION_RE.search(cand_kw):
                continue
            ck = cand_kw.lower()
            cand_keywords.add(ck)
            if not any(m["eat_keyword"] == ck for m in inv_matches):
                inv_matches.append({"name": cand_name, "eat_keyword": ck, "source": "candidate"})

        for food in inv_matches:
            is_blind_cand = inv_is_blind or (food["eat_keyword"].lower() in cand_keywords)
            ok, _ = await self._try_eat_from_inventory(
                food["eat_keyword"],
                food["name"],
                inv,
                commands_tried,
                source_label="inventory",
                allow_blind_candidate=is_blind_cand,
            )
            if ok:
                return SurvivalResult(
                    satisfied=True,
                    source_used="inventory",
                    commands_tried=commands_tried,
                    item_used=food["name"],
                )

        if inv_is_blind:
            blind_res = await self.eat_blind(commands_tried=commands_tried)
            if blind_res.satisfied:
                return blind_res

        # 2. Safe floor food lying in the room (strictly excludes NPC/speech lines)
        room_matches = self.match_foods_in_lines(room, exclude_npc_speech=True)
        for food in room_matches:
            kw = food["eat_keyword"]
            get_key = f"food_room_get:{kw}"
            if self.gate.is_on_cooldown(get_key) or self.gate.is_on_cooldown(f"eat:{kw}"):
                continue
            get_cmd = f"get {kw}"
            commands_tried.append(get_cmd)
            try:
                gres = await self.gate.send(get_cmd, cooldown_key=get_key)
            except FailedActionError:
                continue
            if gres.outcome != "ok":
                continue
            refreshed = await self._refresh_inventory_lines()
            if refreshed:
                inv = refreshed
            elif self._get_item_confirmed(gres.lines):
                inv = [
                    *inv,
                    *[strip_ansi(l) for l in gres.lines],
                    food["name"],
                ]
            ok, _ = await self._try_eat_from_inventory(
                kw, food["name"], inv, commands_tried, source_label="room"
            )
            if ok:
                return SurvivalResult(
                    satisfied=True,
                    source_used="room",
                    commands_tried=commands_tried,
                    item_used=food["name"],
                )

        # 3. Ask Avatar of Hilorex "I need food" when present & >= 1c
        room_joined = "\n".join(strip_ansi(l) for l in room).lower()
        hilorex_present = ("hilorex" in room_joined) or ("avatar" in room_joined)
        if (
            hilorex_present
            and self._has_hilorex_copper_or_unobserved()
            and not self.gate.is_on_cooldown("survival:hilorex_food")
        ):
            ask_cmd = "say I need food"
            commands_tried.append(ask_cmd)
            try:
                hres = await self.gate.send(ask_cmd, cooldown_key="survival:hilorex_food")
            except FailedActionError:
                hres = None
            if hres and hres.outcome == "ok":
                h_joined_low = "\n".join(strip_ansi(l) for l in (hres.lines or [])).lower()
                if any(
                    tok in h_joined_low
                    for tok in ("not enough", "need a copper", "need 1 copper", "cannot afford", "no coins")
                ):
                    self.gate.record_failure(ask_cmd, "hilorex_requires_copper", cooldown_key="survival:hilorex_food")
                    hres = None
            if hres and hres.outcome == "ok":
                appeared_item: Optional[str] = None
                saw_ok = False
                for raw in hres.lines:
                    clean = strip_ansi(raw).strip()
                    if clean.upper() == "OK." or "hilorex says 'ok.'" in clean.lower():
                        saw_ok = True
                    m = HILOREX_APPEAR_RE.match(clean)
                    if m:
                        appeared_item = m.group(1).strip()
                if appeared_item or saw_ok:
                    matched = self.match_foods_in_lines(
                        [appeared_item] if appeared_item else hres.lines,
                        exclude_npc_speech=False,
                    )
                    if matched:
                        target_name = matched[0]["name"]
                        kw = matched[0]["eat_keyword"]
                    else:
                        target_name = appeared_item or "ration"
                        kw = self._derive_keyword(target_name)
                    inv = await self._refresh_inventory_lines()
                    if not self._confirm_item_in_inventory(kw, inv) and not self._confirm_item_in_inventory(
                        target_name, inv
                    ):
                        commands_tried.append(f"get {kw}")
                        try:
                            gres = await self.gate.send(f"get {kw}", cooldown_key=f"hilorex_get:{kw}")
                            if gres.outcome == "ok":
                                refreshed = await self._refresh_inventory_lines()
                                if refreshed:
                                    inv = refreshed
                                elif self._get_item_confirmed(gres.lines):
                                    inv = [
                                        *inv,
                                        *[strip_ansi(l) for l in gres.lines],
                                        target_name,
                                    ]
                        except FailedActionError:
                            pass
                    ok, _ = await self._try_eat_from_inventory(
                        kw, target_name, inv, commands_tried, source_label="hilorex"
                    )
                    if ok:
                        return SurvivalResult(
                            satisfied=True,
                            source_used="hilorex",
                            commands_tried=commands_tried,
                            item_used=target_name,
                        )

        # 4. Cast 'create food' only when class, level, practice, MinPos/style and mana permit
        st = self.db.get_character_state()
        char_class = st.get("class_name")
        char_lvl = int(st.get("level") or 1)
        char_name = st.get("char_name")
        res_type = str(st.get("resource_type") or "mana").strip().lower()
        res_cur = st.get("resource_cur")
        has_create_food_mana = not (
            res_type == "mana" and res_cur is not None and int(res_cur) < 5
        )
        now_cf = self._clock()
        cf_recent_guard = (
            self._last_create_food_cast_ts is not None
            and (now_cf - self._last_create_food_cast_ts) < 30.0
        )
        if (
            self.db.character_has_usable_skill(
                char_class, "create food", char_lvl, char_name=char_name
            )
            and has_create_food_mana
            and not cf_recent_guard
            and not self.gate.is_on_cooldown("survival:create_food")
        ):
            cast_cmd = "cast 'create food'"
            commands_tried.append(cast_cmd)
            try:
                cres = await self.gate.send(cast_cmd, cooldown_key="survival:create_food")
            except FailedActionError:
                cres = None
            if cres and cres.concentration_lost and not self.gate.is_on_cooldown("survival:create_food"):
                commands_tried.append(cast_cmd)
                try:
                    cres = await self.gate.send(cast_cmd, cooldown_key="survival:create_food")
                except FailedActionError:
                    cres = None
            if cres and cres.lines:
                cf_low = "\n".join(strip_ansi(l) for l in cres.lines).lower()
                if any(
                    tok in cf_low
                    for tok in (
                        "don't have enough mana",
                        "not enough mana",
                        "you don't know",
                        "haven't learned",
                    )
                ):
                    self.gate.record_failure(
                        cast_cmd,
                        "create_food_insufficient_mana_or_unlearned",
                        cooldown_key="survival:create_food",
                    )
                    cres = None
            if cres and cres.outcome == "ok":
                self._last_create_food_cast_ts = self._clock()
                spawned_lines = list(cres.lines or [])
                look_lines: list[str] = []
                look_cmd = "look"
                commands_tried.append(look_cmd)
                try:
                    lres = await self.gate.send(look_cmd, cooldown_key="survival:look_food")
                    if lres.outcome == "ok":
                        look_lines = list(lres.lines or [])
                        spawned_lines = list(cres.lines or []) + look_lines
                except FailedActionError:
                    pass

                cleaned_spawned = [strip_item_flags(strip_ansi(l))[0].strip() for l in spawned_lines if strip_ansi(l).strip()]
                created_matches = self.match_foods_in_lines(cleaned_spawned, exclude_npc_speech=True)
                if not created_matches:
                    dynamic_candidates: list[str] = []
                    for raw in cres.lines or []:
                        clean = strip_item_flags(strip_ansi(raw))[0].strip()
                        m_app = HILOREX_APPEAR_RE.match(clean)
                        if m_app:
                            dynamic_candidates.append(m_app.group(1).strip())
                    if not dynamic_candidates:
                        for raw in look_lines:
                            clean = strip_item_flags(strip_ansi(raw))[0].strip()
                            m_room = re.match(
                                r"^(?:A|An|Some)\s+([A-Za-z][A-Za-z' -]{1,40})\s+(?:is|lies|sits)\s+here\.?$",
                                clean,
                                re.IGNORECASE,
                            )
                            if m_room:
                                cand_name = m_room.group(1).strip()
                                if not any(w in cand_name.lower() for w in ("rat", "goblin", "guard", "fountain", "corpse")):
                                    dynamic_candidates.append(cand_name)
                    for cname in dynamic_candidates:
                        ckw = self._derive_keyword(cname)
                        if ckw and not any(m["eat_keyword"] == ckw for m in created_matches):
                            created_matches.append(
                                {
                                    "name": cname,
                                    "eat_keyword": ckw,
                                    "source": "create_food",
                                }
                            )
                for food in created_matches:
                    kw = food["eat_keyword"]
                    commands_tried.append(f"get {kw}")
                    try:
                        gres = await self.gate.send(f"get {kw}", cooldown_key=f"food_get:{kw}")
                    except FailedActionError:
                        gres = None
                    g_low = "\n".join(strip_ansi(l) for l in (gres.lines if gres else [])).lower()
                    if gres is None or gres.outcome != "ok" or any(
                        p in g_low for p in ("can't carry that many", "cannot carry that many", "too many items")
                    ):
                        # Try stowing one spare non-food inventory item into a carried bag and retry `get`
                        bag_map = self.db.get_kv("carried_bag_contents", {}) or {}
                        bag_kws = [str(bk) for bk in bag_map.keys() if bk] if isinstance(bag_map, dict) else []
                        if not bag_kws:
                            bag_kws = ["pack", "bag", "sack"]
                        stow_kw: Optional[str] = None
                        for raw_i in inv:
                            ci = strip_item_flags(strip_ansi(raw_i))[0].strip()
                            ci_low = ci.lower()
                            if (
                                not ci
                                or ci_low.startswith(("you are carrying", "weight:", "nothing", "you aren't", "you are not"))
                                or any(b in ci_low for b in ("backpack", "pack", "sack", "bag"))
                                or kw in ci_low
                            ):
                                continue
                            cand_kw = self._derive_keyword(ci)
                            if cand_kw and cand_kw != kw:
                                stow_kw = cand_kw
                                break
                        if stow_kw:
                            stowed = False
                            for bkw in bag_kws:
                                stow_cmd = f"put {stow_kw} {bkw}"
                                commands_tried.append(stow_cmd)
                                try:
                                    pres = await self.gate.send(stow_cmd, cooldown_key=f"food_stow:{stow_kw}:{bkw}", respect_cooldown=False)
                                    p_low = "\n".join(strip_ansi(l) for l in (pres.lines or [])).lower()
                                    if pres.outcome == "ok" and "put" in p_low:
                                        stowed = True
                                        break
                                except FailedActionError:
                                    continue
                            if stowed:
                                commands_tried.append(f"get {kw}")
                                try:
                                    gres = await self.gate.send(f"get {kw}", cooldown_key=f"food_get_retry:{kw}", respect_cooldown=False)
                                except FailedActionError:
                                    gres = None
                    if gres and gres.outcome == "ok":
                        refreshed = await self._refresh_inventory_lines()
                        if refreshed:
                            inv = refreshed
                        elif self._get_item_confirmed(gres.lines):
                            inv = [
                                *inv,
                                *[strip_ansi(l) for l in gres.lines],
                                food["name"],
                            ]
                        ok, _ = await self._try_eat_from_inventory(
                            kw, food["name"], inv, commands_tried, source_label="create_food"
                        )
                        if ok:
                            return SurvivalResult(
                                satisfied=True,
                                source_used="create_food",
                                commands_tried=commands_tried,
                                item_used=food["name"],
                            )

        # 5. Local or 1-step nearby affordable shop food (<= FOOD_SPEND=12 cp per stop)
        st = self.db.get_character_state()
        cur_rk = st.get("room_key")
        eff_mapper = mapper or self.mapper
        local_offers = self._local_affordable_food_offers(cur_rk)
        for offer in local_offers:
            kw = offer["keyword"]
            buy_cd = f"survival:local_food:{kw}"
            if self.gate.is_on_cooldown(buy_cd):
                continue
            moved_step = False
            if offer["dist"] > 0 and offer["step_dir"]:
                if eff_mapper is not None and hasattr(eff_mapper, "step_move"):
                    ok_m, _ = await eff_mapper.step_move(offer["step_dir"], expected_to_key=offer["room_key"])
                else:
                    try:
                        mres = await self.gate.send(offer["step_dir"], cooldown_key=f"survival:shop_step:{offer['step_dir']}")
                        ok_m = mres.outcome == "ok" and self._move_lines_confirmed(mres.lines)
                        if ok_m:
                            rm_to = self.db.get_room(offer["room_key"])
                            if rm_to:
                                self.db.update_character_vitals(
                                    room_key=offer["room_key"],
                                    room_vnum=rm_to.get("vnum"),
                                    room_title=rm_to.get("title"),
                                    room_area=rm_to.get("area"),
                                )
                    except FailedActionError:
                        ok_m = False
                if not ok_m:
                    continue
                commands_tried.append(offer["step_dir"])
                moved_step = True

            live_offer = await self._verify_live_shop_offer(
                offer["room_key"], offer["item_name"]
            )
            if not live_offer:
                continue
            live_price_cp = normalize_currency_to_copper(live_offer["price"], live_offer["currency"])
            current_state = self.db.get_character_state()
            current_copper = max(
                int(current_state.get("total_copper") or 0),
                int(current_state.get("gold") or 0) * 100,
            )
            if live_price_cp > FOOD_SPEND or current_copper < live_price_cp:
                continue

            try:
                bres, bcmd_used, _ = await execute_buy_exact(
                    self.gate,
                    offer["item_name"],
                    kw,
                    cooldown_key=buy_cd,
                )
            except FailedActionError:
                bres, bcmd_used = None, f"buy {kw}"
            commands_tried.append(bcmd_used)
            if bres and bres.outcome == "ok":
                joined_b = "\n".join(strip_ansi(l) for l in (bres.lines or []))
                if SHOP_BUY_REFUSE_RE.search(joined_b) or not SHOP_BUY_CONFIRM_RE.search(joined_b):
                    continue
                self._debit_resupply_purchase(live_offer["price"], live_offer["currency"])
                ecmd = f"eat {kw}"
                commands_tried.append(ecmd)
                try:
                    eres = await self.gate.send(ecmd, cooldown_key=f"eat:{kw}")
                    if eres.outcome == "ok" and self._eat_confirmed(eres.lines):
                        e_joined = "\n".join(strip_ansi(l) for l in (eres.lines or [])).lower()
                        if not any(h in e_joined for h in EAT_FULLNESS_HINTS):
                            self.learn_food_if_eaten(offer["item_name"], kw, source="local_shop")
                        return SurvivalResult(
                            satisfied=True,
                            source_used="local_shop",
                            commands_tried=commands_tried,
                            item_used=offer["item_name"],
                        )
                except FailedActionError:
                    pass
            if moved_step and cur_rk:
                break

        # 6. Cook a dropped body part
        body_parts: list[tuple[str, str]] = []
        for raw in room + inv:
            clean = strip_ansi(raw).strip()
            for pat, kw in BODY_PART_PATTERNS:
                if pat.search(clean):
                    body_parts.append((clean, kw))
                    break

        for part_line, part_kw in body_parts:
            cook_key = f"survival:cook:{part_kw}"
            if self.gate.is_on_cooldown(cook_key):
                continue
            if not self._confirm_item_in_inventory(part_kw, inv):
                commands_tried.append(f"get {part_kw}")
                try:
                    gres = await self.gate.send(f"get {part_kw}", cooldown_key=f"get_bodypart:{part_kw}")
                    if gres.outcome != "ok":
                        continue
                    refreshed = await self._refresh_inventory_lines()
                    if refreshed:
                        inv = refreshed
                    elif self._get_item_confirmed(gres.lines):
                        inv = [*inv, part_line]
                except FailedActionError:
                    continue
            cook_cmd = f"cook {part_kw}"
            commands_tried.append(cook_cmd)
            try:
                ck_res = await self.gate.send(cook_cmd, cooldown_key=cook_key)
            except FailedActionError:
                continue
            if ck_res.outcome != "ok":
                continue

            cooked_item = part_line
            cooked_fire = False
            cook_confirmed = False
            for raw in ck_res.lines:
                clean_ck = strip_ansi(raw).strip()
                m = COOK_ITEM_RE.match(clean_ck)
                if m:
                    cooked_item = m.group(1).strip()
                    cook_confirmed = True
                    break
                if re.search(r"\bcatches\s+on\s+fire\b.*\bburning\b", clean_ck, re.IGNORECASE):
                    cooked_fire = True
                    cooked_item = f"burnt {part_kw}"
                    cook_confirmed = True
                    break
            refreshed = await self._refresh_inventory_lines()
            if refreshed:
                inv = refreshed
            elif cook_confirmed:
                inv = [*inv, cooked_item]
            matched_inv_name: Optional[str] = None
            for inv_raw in inv:
                inv_clean = strip_ansi(inv_raw).strip()
                if not inv_clean or inv_clean.lower().startswith("you are carrying"):
                    continue
                if re.search(rf"\b{re.escape(part_kw)}\b", inv_clean, re.IGNORECASE):
                    if cooked_fire or any(tok in inv_clean.lower() for tok in ("burnt", "cooked", "roasted", "grilled")):
                        matched_inv_name = inv_clean
                        break
                    matched_inv_name = matched_inv_name or inv_clean
            if matched_inv_name:
                cooked_item = matched_inv_name
            cooked_kw = part_kw if self._confirm_item_in_inventory(part_kw, inv) else self._derive_keyword(cooked_item)
            ok, _ = await self._try_eat_from_inventory(
                cooked_kw, cooked_item, inv, commands_tried, source_label="cooked_body_part"
            )
            if ok:
                return SurvivalResult(
                    satisfied=True,
                    source_used="cooked_body_part",
                    commands_tried=commands_tried,
                    item_used=cooked_item,
                )

        # 7. Safe remote resupply route
        if allow_remote_resupply and self.find_nearest_resupply_destination("food") is not None:
            resup = await self.resupply_remote_needs(
                ["food"],
                mapper=mapper or self.mapper,
                return_to_origin=True,
            )
            commands_tried.extend(resup.get("commands_tried") or [])
            if "food" in (resup.get("satisfied") or []):
                return SurvivalResult(
                    satisfied=True,
                    source_used=resup.get("food_source") or "remote_resupply",
                    commands_tried=commands_tried,
                    item_used=resup.get("food_item"),
                )

        return SurvivalResult(
            satisfied=False,
            source_used=None,
            commands_tried=commands_tried,
            reason="no_viable_food_source",
        )

    # ------------------------------------------------------------------
    # Ordered water planner (no bare "drink", never repeat failed option)
    # ------------------------------------------------------------------
    def _current_room_lines_from_db(self) -> list[str]:
        import json as _json

        st = self.db.get_character_state()
        rk = st.get("room_key")
        if not rk:
            return []
        rm = self.db.get_room(rk)
        if not rm:
            return []
        lines: list[str] = []
        for field in ("title", "description", "raw_ansi_look"):
            val = rm.get(field)
            if val:
                for ln in str(val).splitlines():
                    clean_ln = strip_ansi(ln).strip()
                    if clean_ln and clean_ln not in lines:
                        lines.append(clean_ln)
        for jfield in ("items_seen_json", "mobs_seen_json"):
            raw_j = rm.get(jfield)
            if raw_j:
                try:
                    arr = _json.loads(raw_j)
                    if isinstance(arr, list):
                        for entry in arr:
                            clean_e = strip_ansi(str(entry)).strip()
                            if clean_e and clean_e not in lines:
                                lines.append(clean_e)
                except Exception:
                    pass
        return lines

    def _find_fountain_keyword_in_room(self, room_lines: list[str]) -> Optional[str]:
        for raw in room_lines:
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            if _HAZARD_LIQUID_RE.search(clean):
                continue
            for exact in FOUNTAIN_TEXTS:
                if exact.lower() in clean.lower():
                    return "fountain"
            if FOUNTAIN_LINE_RE.search(clean):
                low = clean.lower()
                for kw in _WATER_SOURCE_KEYWORDS:
                    if kw == "well":
                        if _WELL_WATER_RE.search(clean):
                            return "well"
                    elif re.search(rf"\b{re.escape(kw)}\b", low):
                        return kw
                return "fountain"
        return None

    def _find_water_container_candidates(self, inv_lines: list[str]) -> list[str]:
        candidates: list[str] = []
        seen: set[str] = set()
        water_rows = [
            r
            for r in self.db.get_consumables(identified_only=False)
            if str(r.get("role") or "").strip().lower() == "water"
            and int(r.get("count") or 0) > 0
        ]
        for raw in inv_lines:
            low = strip_ansi(raw).strip().lower()
            if not low:
                continue
            for row in water_rows:
                kw = str(row.get("keyword") or "").strip().lower()
                nm = str(row.get("item_name") or "").strip().lower()
                if kw and (
                    (nm and nm in low)
                    or re.search(rf"\b{re.escape(kw)}\b", low)
                    or kw in low
                ):
                    if kw not in seen:
                        seen.add(kw)
                        candidates.append(kw)
            for c in WATER_CONTAINERS:
                if re.search(rf"\b{re.escape(c)}\b", low) and c not in seen:
                    seen.add(c)
                    candidates.append(c)
        return candidates

    def _find_water_container_in_inventory(self, inv_lines: list[str]) -> Optional[str]:
        cands = self._find_water_container_candidates(inv_lines)
        return cands[0] if cands else None

    async def _ensure_help_topic_verified(self, topic: str) -> Optional[str]:
        t_low = topic.strip().lower()
        body = self.db.get_help_topic_body(t_low)
        if not body:
            cap = self.db.get_command_capture(f"help {t_low}")
            if cap:
                body = cap.get("plain_text")
        if body and body.strip() and "no help on that word" not in body.lower():
            return body
        cd_key = f"survival:help:{t_low}"
        if self.gate.is_on_cooldown(cd_key):
            return None
        try:
            hres = await self.gate.send(f"help {t_low}", cooldown_key=cd_key)
        except FailedActionError:
            return None
        if hres.outcome == "ok" and hres.lines:
            raw = "\n".join(hres.lines)
            plain = "\n".join(strip_ansi(l) for l in hres.lines)
            if plain.strip() and "no help on that word" not in plain.lower():
                self.db.save_command_capture(f"help {t_low}", raw, plain)
                self.db.upsert_help_topic(
                    primary_keyword=t_low.upper(),
                    min_level=0,
                    aliases=[t_low.upper()],
                    keywords_raw=t_low.upper(),
                    body_raw_ansi=raw,
                    body_plain=plain,
                )
                return plain
        return None

    async def _fill_water_container_from_fountain(
        self,
        fountain_kw: str,
        inv_lines: list[str],
        commands_tried: list[str],
    ) -> Optional[str]:
        container = self._find_water_container_in_inventory(inv_lines)
        if not container:
            return None
        help_fill = await self._ensure_help_topic_verified("fill")
        if not help_fill or not re.search(r"\bfill\b", help_fill, re.IGNORECASE):
            return None
        cd_key = f"water:fill:{container}:{fountain_kw}"
        if self.gate.is_on_cooldown(cd_key):
            return None
        fcmd = f"fill {container} {fountain_kw}"
        commands_tried.append(fcmd)
        try:
            fres = await self.gate.send(fcmd, cooldown_key=cd_key)
        except FailedActionError:
            return None
        if fres.outcome != "ok":
            return None
        joined = "\n".join(strip_ansi(l) for l in fres.lines).lower()
        if any(err in joined for err in ("don't see", "can't fill", "cannot fill", "not a container", "already full")):
            if "already full" in joined:
                return container
            return None
        return container

    async def satisfy_thirst(
        self,
        *,
        room_lines: Optional[list[str]] = None,
        inventory_lines: Optional[list[str]] = None,
        allow_remote_resupply: bool = True,
        mapper: Optional[Any] = None,
    ) -> SurvivalResult:
        """Satisfy thirst in strict order, never repeating a failed option before cooldown:
        1. Fountain in room (e.g. 'A fancy stone fountain spouts water here.') -> `drink fountain` (+ `fill <container> fountain`)
        2. `cast 'create spring'` (if class has skill) -> `drink spring`
        3. `cast 'create water' <container>` (if class has skill & container in inv) -> `drink <container>`
        4. Existing filled container in inventory -> `drink <container>`
        5. Safe remote route (or recall fallback) to nearest known town fountain -> drink + fill
        """
        commands_tried: list[str] = []
        room = list(room_lines) if room_lines is not None else self._current_room_lines_from_db()
        inv = list(inventory_lines) if inventory_lines is not None else await self._refresh_inventory_lines()

        # 1. Fountain in room
        fountain_kw = self._find_fountain_keyword_in_room(room)
        if fountain_kw and not self.gate.is_on_cooldown(f"water:fountain:{fountain_kw}"):
            cmd = f"drink {fountain_kw}"
            commands_tried.append(cmd)
            try:
                res = await self.gate.send(cmd, cooldown_key=f"water:fountain:{fountain_kw}")
                if res.outcome == "ok" and self._drink_confirmed(res.lines):
                    self.record_stomach_text("\n".join(res.lines or []))
                    filled = await self._fill_water_container_from_fountain(
                        fountain_kw, inv, commands_tried
                    )
                    return SurvivalResult(
                        satisfied=True,
                        source_used="room_fountain",
                        commands_tried=commands_tried,
                        item_used=fountain_kw,
                        filled_container=filled,
                    )
            except FailedActionError:
                pass

        st = self.db.get_character_state()
        char_class = st.get("class_name")
        char_lvl = int(st.get("level") or 1)
        char_name = st.get("char_name")

        # 2. cast 'create spring' if practised
        if self.db.character_has_usable_skill(
            char_class, "create spring", char_lvl, char_name=char_name
        ) and not self.gate.is_on_cooldown("water:create_spring"):
            cmd = "cast 'create spring'"
            commands_tried.append(cmd)
            try:
                cres = await self.gate.send(cmd, cooldown_key="water:create_spring")
                if cres.outcome == "ok" and not self.gate.is_on_cooldown("water:drink_spring"):
                    dcmd = "drink spring"
                    commands_tried.append(dcmd)
                    dres = await self.gate.send(dcmd, cooldown_key="water:drink_spring")
                    if dres.outcome == "ok" and self._drink_confirmed(dres.lines):
                        self.record_stomach_text("\n".join(dres.lines or []))
                        filled = await self._fill_water_container_from_fountain(
                            "spring", inv, commands_tried
                        )
                        return SurvivalResult(
                            satisfied=True,
                            source_used="create_spring",
                            commands_tried=commands_tried,
                            item_used="spring",
                            filled_container=filled,
                        )
            except FailedActionError:
                pass

        # 3. cast 'create water' <container> if practised
        container = self._find_water_container_in_inventory(inv)
        if (
            container
            and self.db.character_has_usable_skill(
                char_class, "create water", char_lvl, char_name=char_name
            )
            and not self.gate.is_on_cooldown(f"water:create_water:{container}")
        ):
            cmd = f"cast 'create water' {container}"
            commands_tried.append(cmd)
            try:
                cres = await self.gate.send(cmd, cooldown_key=f"water:create_water:{container}")
                if cres.outcome == "ok" and not self.gate.is_on_cooldown(f"water:drink:{container}"):
                    dcmd = f"drink {container}"
                    commands_tried.append(dcmd)
                    dres = await self.gate.send(dcmd, cooldown_key=f"water:drink:{container}")
                    if dres.outcome == "ok" and self._drink_confirmed(dres.lines):
                        self.record_stomach_text("\n".join(dres.lines or []))
                        return SurvivalResult(
                            satisfied=True,
                            source_used="create_water",
                            commands_tried=commands_tried,
                            item_used=container,
                        )
            except FailedActionError:
                pass

        # 4. Existing water container in inventory (only specific named container, never bare 'drink')
        for cand_container in self._find_water_container_candidates(inv):
            if self.gate.is_on_cooldown(f"water:container:{cand_container}"):
                continue
            dcmd = f"drink {cand_container}"
            commands_tried.append(dcmd)
            try:
                dres = await self.gate.send(dcmd, cooldown_key=f"water:container:{cand_container}")
                if dres.outcome == "ok" and self._drink_confirmed(dres.lines):
                    self.record_stomach_text("\n".join(dres.lines or []))
                    return SurvivalResult(
                        satisfied=True,
                        source_used="inventory_container",
                        commands_tried=commands_tried,
                        item_used=cand_container,
                    )
                self.gate.record_failure(
                    f"drink_{cand_container}",
                    "drink_unconfirmed",
                    cooldown_key=f"water:container:{cand_container}",
                )
            except FailedActionError:
                pass

        # 5. Remote town fountain / water shop fallback (with recall escape if needed)
        if allow_remote_resupply and self.find_nearest_resupply_destination("water") is not None:
            resup = await self.resupply_remote_needs(
                ["water"],
                mapper=mapper or self.mapper,
                return_to_origin=True,
            )
            commands_tried.extend(resup.get("commands_tried") or [])
            if "water" in (resup.get("satisfied") or []):
                return SurvivalResult(
                    satisfied=True,
                    source_used=resup.get("water_source") or "remote_fountain",
                    commands_tried=commands_tried,
                    item_used=resup.get("water_item"),
                    filled_container=resup.get("filled_container"),
                )

        return SurvivalResult(
            satisfied=False,
            source_used=None,
            commands_tried=commands_tried,
            reason="no_viable_water_source",
        )

    # ------------------------------------------------------------------
    # Remote Food / Water / Heal / Light Resupply Routing
    # ------------------------------------------------------------------
    def _resupply_can_afford(self, price: Optional[int], currency: str = "gold") -> bool:
        if price is None or int(price) <= 0:
            return True
        if self.supplies is not None and hasattr(self.supplies, "can_afford"):
            return bool(self.supplies.can_afford(int(price), currency))
        st = self.db.get_character_state()
        gold = int(st.get("gold") or 0)
        copper = int(st.get("total_copper") or 0)
        eff_copper = max(copper, gold * 100) if copper > 0 else gold * 100
        cur = (currency or "gold").strip().lower()
        mult = 500 if "plat" in cur else (10 if "silver" in cur else (1 if "copper" in cur else 100))
        return eff_copper >= int(price) * mult

    def _debit_resupply_purchase(self, price: Optional[int], currency: str = "gold") -> None:
        if price is None or int(price) <= 0:
            return
        if self.supplies is not None and hasattr(self.supplies, "_debit_currency"):
            self.supplies._debit_currency(int(price), currency)
            return
        st = self.db.get_character_state()
        prev_c = int(st.get("total_copper") or 0)
        gold = int(st.get("gold") or 0)
        eff_copper = max(prev_c, gold * 100) if prev_c > 0 else gold * 100
        cur = (currency or "gold").strip().lower()
        mult = 500 if "plat" in cur else (10 if "silver" in cur else (1 if "copper" in cur else 100))
        new_c = max(0, eff_copper - int(price) * mult)
        if prev_c > 0 or (new_c % 100) != 0:
            self.db.update_character_vitals(gold=new_c // 100, total_copper=new_c)
        else:
            self.db.update_character_vitals(gold=new_c // 100)

    def _get_recall_hub_room_key(self) -> Optional[str]:
        for ent in self.db.get_knat_entities():
            if str(ent.get("role") or "").lower() in ("recall_hub", "hilorex", "town_square", "fountain") and ent.get("room_key"):
                return str(ent["room_key"])
        rm = self.db.conn.execute(
            "SELECT room_key FROM rooms WHERE dangerous = 0 AND aggro_on_entry = 0 AND is_quest_hub = 1 ORDER BY vnum ASC LIMIT 1"
        ).fetchone()
        return str(rm["room_key"]) if rm else None

    def find_nearest_resupply_destination(
        self,
        need: str,
        *,
        from_room_key: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Locate nearest known verified safe room for water, food, heal, or light resupply."""
        need_l = need.strip().lower()
        cur_key = from_room_key or self.db.get_character_state().get("room_key")
        recall_key = self._get_recall_hub_room_key()
        candidates: list[dict[str, Any]] = []

        if need_l in ("water", "thirst"):
            rooms = self.db.conn.execute(
                "SELECT room_key, vnum, title, area, description, items_seen_json, raw_ansi_look FROM rooms WHERE dangerous = 0 AND aggro_on_entry = 0"
            ).fetchall()
            for r in rooms:
                blob = " ".join(
                    str(r[k] or "") for k in ("title", "description", "items_seen_json", "raw_ansi_look")
                )
                if FOUNTAIN_LINE_RE.search(blob) and not _HAZARD_LIQUID_RE.search(blob):
                    fkw = self._find_fountain_keyword_in_room([blob]) or "fountain"
                    candidates.append(
                        {
                            "need": "water",
                            "kind": "fountain",
                            "room_key": r["room_key"],
                            "keyword": fkw,
                            "item_name": fkw,
                        }
                    )
            for ent in self.db.get_knat_entities("fountain"):
                if ent.get("room_key"):
                    candidates.append(
                        {
                            "need": "water",
                            "kind": "fountain",
                            "room_key": ent["room_key"],
                            "keyword": "fountain",
                            "item_name": ent.get("name") or "fountain",
                        }
                    )
            for s in self.db.conn.execute(
                """
                SELECT si.item_name, si.price, si.currency, s.room_key
                FROM shop_items si JOIN shops s ON s.shop_key = si.shop_key
                JOIN rooms r ON r.room_key = s.room_key
                WHERE r.dangerous = 0 AND r.aggro_on_entry = 0
                ORDER BY si.price ASC
                """
            ).fetchall():
                low_i = str(s["item_name"] or "").lower()
                if any(wc in low_i for wc in WATER_CONTAINERS):
                    candidates.append(
                        {
                            "need": "water",
                            "kind": "shop",
                            "room_key": s["room_key"],
                            "keyword": self._derive_keyword(s["item_name"]),
                            "item_name": s["item_name"],
                            "price": int(s["price"] or 0),
                            "currency": s["currency"] or "gold",
                        }
                    )

        elif need_l in ("food", "hunger"):
            known_foods = {f["name"].lower(): f["eat_keyword"] for f in self.db.get_food_items()}
            food_pat = re.compile(r"\b(?:bread|loaf|ration|steak|meat|apple|pear|herring|mushroom|berry|pie|cheese|pastry|cake|jerky|food)\b", re.IGNORECASE)
            for s in self.db.conn.execute(
                """
                SELECT si.item_name, si.price, si.currency, s.shopkeeper, s.room_key
                FROM shop_items si JOIN shops s ON s.shop_key = si.shop_key
                JOIN rooms r ON r.room_key = s.room_key
                WHERE r.dangerous = 0 AND r.aggro_on_entry = 0
                ORDER BY si.price ASC
                """
            ).fetchall():
                iname = str(s["item_name"] or "")
                low_i = iname.lower()
                matched_kw = next((kw for fn, kw in known_foods.items() if fn in low_i), None)
                if matched_kw or food_pat.search(low_i):
                    candidates.append(
                        {
                            "need": "food",
                            "kind": "shop",
                            "room_key": s["room_key"],
                            "keyword": matched_kw or self._derive_keyword(iname),
                            "item_name": iname,
                            "price": int(s["price"] or 0),
                            "currency": s["currency"] or "gold",
                        }
                    )
            for ent in self.db.get_knat_entities("hilorex"):
                if ent.get("room_key"):
                    candidates.append(
                        {
                            "need": "food",
                            "kind": "hilorex",
                            "room_key": ent["room_key"],
                            "keyword": "hilorex",
                            "item_name": "Avatar of Hilorex",
                        }
                    )

        elif need_l in ("heal", "heals", "healing"):
            heal_pat = re.compile(r"\b(?:wehesl|heal|restoration|cure\s+(?:light|serious|critical))\b", re.IGNORECASE)
            for s in self.db.conn.execute(
                """
                SELECT si.item_name, si.price, si.currency, s.shopkeeper, s.room_key
                FROM shop_items si JOIN shops s ON s.shop_key = si.shop_key
                JOIN rooms r ON r.room_key = s.room_key
                WHERE r.dangerous = 0 AND r.aggro_on_entry = 0
                ORDER BY si.price ASC
                """
            ).fetchall():
                iname = str(s["item_name"] or "")
                if heal_pat.search(iname) or "nestor" in str(s["shopkeeper"] or "").lower() and "scroll" in iname.lower():
                    candidates.append(
                        {
                            "need": "heal",
                            "kind": "shop",
                            "room_key": s["room_key"],
                            "keyword": self._derive_keyword(iname),
                            "item_name": iname,
                            "price": int(s["price"] or 0),
                            "currency": s["currency"] or "gold",
                        }
                    )

        elif need_l == "light":
            light_pat = re.compile(r"\b(?:torch|lantern|candle|lamp|light|everburning)\b", re.IGNORECASE)
            for s in self.db.conn.execute(
                """
                SELECT si.item_name, si.price, si.currency, s.shopkeeper, s.room_key
                FROM shop_items si JOIN shops s ON s.shop_key = si.shop_key
                JOIN rooms r ON r.room_key = s.room_key
                WHERE r.dangerous = 0 AND r.aggro_on_entry = 0
                ORDER BY si.price ASC
                """
            ).fetchall():
                iname = str(s["item_name"] or "")
                it_row = self.db.conn.execute(
                    "SELECT item_type, wear_location FROM items WHERE LOWER(name) = LOWER(?) LIMIT 1",
                    (iname,),
                ).fetchone()
                is_light_type = bool(
                    it_row and (str(it_row["item_type"] or "").lower() == "light" or str(it_row["wear_location"] or "").lower() == "light")
                )
                if is_light_type or light_pat.search(iname):
                    candidates.append(
                        {
                            "need": "light",
                            "kind": "shop",
                            "room_key": s["room_key"],
                            "keyword": self._derive_keyword(iname),
                            "item_name": iname,
                            "price": int(s["price"] or 0),
                            "currency": s["currency"] or "gold",
                        }
                    )

        if not candidates:
            return None

        best: Optional[tuple[int, int, dict[str, Any]]] = None
        char_lvl = self._char_level_for_path()
        now_utc = self._now_utc()
        for idx, cand in enumerate(candidates):
            rkey = cand.get("room_key")
            if not rkey:
                continue
            if cur_key == rkey:
                return {**cand, "path_steps": 0, "via_recall": False}
            direct = (
                find_shortest_path(
                    self.db,
                    cur_key,
                    rkey,
                    avoid_dangerous=True,
                    char_level=char_lvl,
                    now_utc=now_utc,
                )
                if cur_key
                else None
            )
            if direct is not None:
                rank = (0, len(direct), idx)
                if best is None or (rank[0], rank[1]) < (best[0], best[1]):
                    best = (0, len(direct), {**cand, "path_steps": len(direct), "via_recall": False})
                continue
            if recall_key:
                if recall_key == rkey:
                    cand_score = (1, 1)
                    if best is None or cand_score < (best[0], best[1]):
                        best = (1, 1, {**cand, "path_steps": 1, "via_recall": True, "recall_hub": recall_key})
                else:
                    rpath = find_shortest_path(
                        self.db,
                        recall_key,
                        rkey,
                        avoid_dangerous=True,
                        char_level=char_lvl,
                        now_utc=now_utc,
                    )
                    if rpath is not None:
                        cand_score = (1, len(rpath) + 1)
                        if best is None or cand_score < (best[0], best[1]):
                            best = (1, len(rpath) + 1, {**cand, "path_steps": len(rpath), "via_recall": True, "recall_hub": recall_key})

        return best[2] if best is not None else None

    async def _travel_to_room_safe(
        self,
        dest_room_key: str,
        *,
        mapper: Optional[Any] = None,
        commands_tried: Optional[list[str]] = None,
    ) -> tuple[bool, bool]:
        """Travel over verified safe edges to dest_room_key, using recall fallback if disconnected."""
        used_recall = False
        st_travel = self.db.get_character_state()
        cur_key = st_travel.get("room_key")
        if cur_key == dest_room_key:
            return True, False

        char_lvl = self._char_level_for_path(st_travel)
        now_utc = self._now_utc()
        path = (
            find_shortest_path(
                self.db,
                cur_key,
                dest_room_key,
                avoid_dangerous=True,
                char_level=char_lvl,
                now_utc=now_utc,
            )
            if cur_key
            else None
        )
        if path is None:
            rec = await self.attempt_recall_escape(cooldown_key="survival:resupply_recall")
            if not rec.get("recalled"):
                return False, False
            used_recall = True
            if commands_tried is not None and rec.get("command"):
                commands_tried.append(str(rec["command"]))
            cur_after = self.db.get_character_state().get("room_key")
            if cur_after == cur_key or not cur_after:
                hub = self._get_recall_hub_room_key()
                if hub:
                    hub_rm = self.db.get_room(hub)
                    if hub_rm:
                        self.db.update_character_vitals(
                            room_key=hub,
                            room_vnum=hub_rm["vnum"],
                            room_title=hub_rm["title"],
                            room_area=hub_rm["area"],
                        )
                    cur_after = hub
            if cur_after == dest_room_key:
                return True, True
            path = (
                find_shortest_path(
                    self.db,
                    cur_after,
                    dest_room_key,
                    avoid_dangerous=True,
                    char_level=char_lvl,
                    now_utc=self._now_utc(),
                )
                if cur_after
                else None
            )
            if path is None:
                return False, True

        eff_mapper = mapper or self.mapper
        for idx, (direction, next_key) in enumerate(path):
            if commands_tried is not None:
                commands_tried.append(direction)
            if eff_mapper is not None and hasattr(eff_mapper, "step_move"):
                ok_m, _ = await eff_mapper.step_move(direction, expected_to_key=next_key)
                if not ok_m:
                    return False, used_recall
            else:
                try:
                    mres = await self.gate.send(direction, cooldown_key=f"survival:route:{direction}:{idx}")
                except FailedActionError:
                    return False, used_recall
                if mres.outcome != "ok" or not self._move_lines_confirmed(mres.lines):
                    return False, used_recall
                nxt_rm = self.db.get_room(next_key)
                if nxt_rm:
                    self.db.update_character_vitals(
                        room_key=next_key,
                        room_vnum=nxt_rm["vnum"],
                        room_title=nxt_rm["title"],
                        room_area=nxt_rm["area"],
                    )
        return True, used_recall

    async def resupply_remote_needs(
        self,
        needs: list[str],
        *,
        mapper: Optional[Any] = None,
        return_to_origin: bool = True,
    ) -> dict[str, Any]:
        """Travel safely (or recall) to verified town fountains/shops to satisfy food/water/heal/light, then resume."""
        st_start = self.db.get_character_state()
        origin_room = st_start.get("room_key")
        commands_tried: list[str] = []
        satisfied: list[str] = []
        failed: dict[str, str] = {}
        out_meta: dict[str, Any] = {}
        eff_mapper = mapper or self.mapper

        for raw_need in needs:
            need = raw_need.strip().lower()
            if need == "thirst":
                need = "water"
            elif need == "hunger":
                need = "food"
            elif need in ("heals", "healing"):
                need = "heal"

            dest = self.find_nearest_resupply_destination(need)
            if dest is None:
                failed[need] = f"no_known_destination_for:{need}"
                continue

            if dest.get("kind") == "shop" and not self._resupply_can_afford(dest.get("price"), str(dest.get("currency") or "gold")):
                failed[need] = f"insufficient_funds_for:{dest.get('item_name')}"
                continue

            arrived, used_recall = await self._travel_to_room_safe(
                dest["room_key"],
                mapper=eff_mapper,
                commands_tried=commands_tried,
            )
            if not arrived:
                failed[need] = f"unreachable:{dest['room_key']}"
                continue

            if need == "water":
                if dest["kind"] == "fountain":
                    fkw = dest["keyword"]
                    dcmd = f"drink {fkw}"
                    commands_tried.append(dcmd)
                    try:
                        dres = await self.gate.send(dcmd, cooldown_key=f"survival:remote_drink:{fkw}")
                    except FailedActionError as exc:
                        failed[need] = str(exc)
                        continue
                    if dres.outcome != "ok" or not self._drink_confirmed(dres.lines):
                        failed[need] = dres.failure_reason or dres.outcome or "drink_unconfirmed"
                        continue
                    self.record_stomach_text("\n".join(dres.lines or []))
                    inv_now = await self._refresh_inventory_lines()
                    filled = await self._fill_water_container_from_fountain(fkw, inv_now, commands_tried)
                    satisfied.append("water")
                    out_meta["water_source"] = "remote_fountain_via_recall" if used_recall else "remote_fountain"
                    out_meta["water_item"] = fkw
                    if filled:
                        out_meta["filled_container"] = filled
                else:
                    live_offer = await self._verify_live_shop_offer(
                        dest["room_key"], str(dest.get("item_name") or "")
                    )
                    if not live_offer:
                        failed[need] = "live_shop_offer_unverified"
                        continue
                    live_price_cp = normalize_currency_to_copper(live_offer["price"], live_offer["currency"])
                    current_state = self.db.get_character_state()
                    current_copper = max(int(current_state.get("total_copper") or 0), int(current_state.get("gold") or 0) * 100)
                    if current_copper < live_price_cp:
                        failed[need] = "live_shop_offer_unaffordable"
                        continue
                    kw = dest["keyword"]
                    bcmd = f"buy {kw}"
                    commands_tried.append(bcmd)
                    try:
                        bres = await self.gate.send(bcmd, cooldown_key=f"survival:remote_buy:{kw}")
                    except FailedActionError as exc:
                        failed[need] = str(exc)
                        continue
                    if bres.outcome != "ok":
                        failed[need] = bres.failure_reason or bres.outcome
                        continue
                    buy_text = "\n".join(strip_ansi(line) for line in (bres.lines or []))
                    if SHOP_BUY_REFUSE_RE.search(buy_text) or not SHOP_BUY_CONFIRM_RE.search(buy_text):
                        failed[need] = "purchase_unconfirmed"
                        continue
                    self._debit_resupply_purchase(live_offer["price"], live_offer["currency"])
                    dcmd = f"drink {kw}"
                    commands_tried.append(dcmd)
                    try:
                        dres = await self.gate.send(dcmd, cooldown_key=f"survival:remote_drink:{kw}")
                        if dres.outcome == "ok" and self._drink_confirmed(dres.lines):
                            self.record_stomach_text("\n".join(dres.lines or []))
                            satisfied.append("water")
                            out_meta["water_source"] = "remote_shop"
                            out_meta["water_item"] = dest["item_name"]
                        else:
                            failed[need] = dres.failure_reason or dres.outcome or "drink_unconfirmed"
                    except FailedActionError as exc:
                        failed[need] = str(exc)

            elif need == "food":
                if dest["kind"] == "hilorex":
                    h_res = await self.satisfy_hunger(
                        room_lines=["Avatar of Hilorex stands here."],
                        allow_remote_resupply=False,
                    )
                    commands_tried.extend(h_res.commands_tried)
                    if h_res.satisfied:
                        satisfied.append("food")
                        out_meta["food_source"] = "remote_hilorex"
                        out_meta["food_item"] = h_res.item_used
                    else:
                        failed[need] = h_res.reason or "hilorex_failed"
                else:
                    live_offer = await self._verify_live_shop_offer(
                        dest["room_key"], str(dest.get("item_name") or "")
                    )
                    if not live_offer:
                        failed[need] = "live_shop_offer_unverified"
                        continue
                    live_price_cp = normalize_currency_to_copper(live_offer["price"], live_offer["currency"])
                    current_state = self.db.get_character_state()
                    current_copper = max(int(current_state.get("total_copper") or 0), int(current_state.get("gold") or 0) * 100)
                    if current_copper < live_price_cp:
                        failed[need] = "live_shop_offer_unaffordable"
                        continue
                    kw = dest["keyword"]
                    try:
                        bres, bcmd, _ = await execute_buy_exact(
                            self.gate,
                            dest.get("item_name"),
                            kw,
                            cooldown_key=f"survival:remote_buy_food:{kw}",
                        )
                    except FailedActionError as exc:
                        commands_tried.append(f"buy {kw}")
                        failed[need] = str(exc)
                        continue
                    commands_tried.append(bcmd)
                    if not bres or bres.outcome != "ok":
                        failed[need] = (bres.failure_reason or bres.outcome) if bres else "buy_failed"
                        continue
                    buy_text = "\n".join(strip_ansi(line) for line in (bres.lines or []))
                    if SHOP_BUY_REFUSE_RE.search(buy_text) or not SHOP_BUY_CONFIRM_RE.search(buy_text):
                        failed[need] = "purchase_unconfirmed"
                        continue
                    self._debit_resupply_purchase(live_offer["price"], live_offer["currency"])
                    ecmd = f"eat {kw}"
                    commands_tried.append(ecmd)
                    try:
                        eres = await self.gate.send(ecmd, cooldown_key=f"survival:remote_eat:{kw}")
                        if eres.outcome == "ok" and self._eat_confirmed(eres.lines):
                            e_joined = "\n".join(strip_ansi(l) for l in eres.lines).lower()
                            if not any(h in e_joined for h in EAT_FULLNESS_HINTS):
                                self.learn_food_if_eaten(dest["item_name"], kw, source="remote_shop")
                            satisfied.append("food")
                            out_meta["food_source"] = "remote_shop_via_recall" if used_recall else "remote_shop"
                            out_meta["food_item"] = dest["item_name"]
                        else:
                            failed[need] = eres.failure_reason or eres.outcome or "eat_unconfirmed"
                    except FailedActionError as exc:
                        failed[need] = str(exc)

            elif need == "heal":
                live_offer = await self._verify_live_shop_offer(
                    dest["room_key"], str(dest.get("item_name") or "")
                )
                if not live_offer:
                    failed[need] = "live_shop_offer_unverified"
                    continue
                live_price_cp = normalize_currency_to_copper(live_offer["price"], live_offer["currency"])
                current_state = self.db.get_character_state()
                current_copper = max(int(current_state.get("total_copper") or 0), int(current_state.get("gold") or 0) * 100)
                if current_copper < live_price_cp:
                    failed[need] = "live_shop_offer_unaffordable"
                    continue
                kw = dest["keyword"]
                bcmd = f"buy {kw}"
                commands_tried.append(bcmd)
                try:
                    bres = await self.gate.send(bcmd, cooldown_key=f"survival:remote_buy_heal:{kw}")
                    if bres.outcome == "ok":
                        buy_text = "\n".join(strip_ansi(line) for line in (bres.lines or []))
                        if SHOP_BUY_REFUSE_RE.search(buy_text) or not SHOP_BUY_CONFIRM_RE.search(buy_text):
                            failed[need] = "purchase_unconfirmed"
                            continue
                        self._debit_resupply_purchase(live_offer["price"], live_offer["currency"])
                        item_key = "scroll_wehesl" if "wehesl" in str(dest["item_name"]).lower() else f"shop_{kw}"
                        self.db.upsert_consumable(
                            item_key=item_key,
                            item_name=dest["item_name"],
                            keyword=kw,
                            item_type="scroll",
                            role="healing",
                            count_delta=1,
                            identified=True,
                            source_type="shop",
                            source_room_key=dest["room_key"],
                            price=live_offer["price"],
                            needs_verification=False,
                        )
                        satisfied.append("heal")
                        out_meta["heal_item"] = dest["item_name"]
                    else:
                        failed[need] = bres.failure_reason or bres.outcome
                except FailedActionError as exc:
                    failed[need] = str(exc)

            elif need == "light":
                live_offer = await self._verify_live_shop_offer(
                    dest["room_key"], str(dest.get("item_name") or "")
                )
                if not live_offer:
                    failed[need] = "live_shop_offer_unverified"
                    continue
                live_price_cp = normalize_currency_to_copper(live_offer["price"], live_offer["currency"])
                current_state = self.db.get_character_state()
                current_copper = max(int(current_state.get("total_copper") or 0), int(current_state.get("gold") or 0) * 100)
                if current_copper < live_price_cp:
                    failed[need] = "live_shop_offer_unaffordable"
                    continue
                kw = dest["keyword"]
                bcmd = f"buy {kw}"
                commands_tried.append(bcmd)
                try:
                    bres = await self.gate.send(bcmd, cooldown_key=f"survival:remote_buy_light:{kw}")
                except FailedActionError as exc:
                    failed[need] = str(exc)
                    continue
                if bres.outcome != "ok":
                    failed[need] = bres.failure_reason or bres.outcome
                    continue
                buy_text = "\n".join(strip_ansi(line) for line in (bres.lines or []))
                if SHOP_BUY_REFUSE_RE.search(buy_text) or not SHOP_BUY_CONFIRM_RE.search(buy_text):
                    failed[need] = "purchase_unconfirmed"
                    continue
                self._debit_resupply_purchase(live_offer["price"], live_offer["currency"])
                hcmd = f"hold {kw}"
                commands_tried.append(hcmd)
                try:
                    hres = await self.gate.send(hcmd, cooldown_key=f"survival:remote_hold_light:{kw}")
                    h_low = "\n".join(strip_ansi(l) for l in (hres.lines or [])).lower()
                    hold_refused = not h_low.strip() or any(
                        tok in h_low for tok in ("don't have", "do not have", "you can't", "you cannot", "in your dreams", "huh?")
                    )
                    if hres.outcome == "ok" and not hold_refused:
                        self.db.upsert_equipped_gear(
                            slot="light",
                            item_key=None,
                            item_name=dest["item_name"],
                            keyword=kw,
                            score=1.0,
                        )
                        self.db.set_kv("light_needed", False)
                        satisfied.append("light")
                        out_meta["light_item"] = dest["item_name"]
                    else:
                        failed[need] = hres.failure_reason or hres.outcome or "hold_unconfirmed"
                except FailedActionError as exc:
                    failed[need] = str(exc)

        resumed_origin = False
        if return_to_origin and origin_room:
            cur_end = self.db.get_character_state().get("room_key")
            if cur_end == origin_room:
                resumed_origin = True
            elif cur_end and (
                find_shortest_path(
                    self.db,
                    cur_end,
                    origin_room,
                    avoid_dangerous=True,
                    char_level=self._char_level_for_path(),
                    now_utc=self._now_utc(),
                )
                is not None
            ):
                resumed_origin, _ = await self._travel_to_room_safe(
                    origin_room,
                    mapper=eff_mapper,
                    commands_tried=commands_tried,
                )

        return {
            "satisfied": satisfied,
            "failed": failed,
            "commands_tried": commands_tried,
            "resumed_origin": resumed_origin,
            "origin_room_key": origin_room,
            **out_meta,
        }

    # ------------------------------------------------------------------
    # Blood points (bp) fatal-0 guard, early refill & method learning
    # ------------------------------------------------------------------
    def uses_blood_points(self) -> bool:
        st = self.db.get_character_state()
        cls = (st.get("class_name") or "").strip().lower()
        race = (st.get("race") or "").strip().lower()
        if cls in BP_CLASSES or race in BP_CLASSES:
            return True
        if cls:
            return False
        return (st.get("resource_type") or "").strip().lower() == "bp"

    def can_spend_bp(self, estimated_cost: int) -> tuple[bool, str]:
        """Rule 4: bp reaching 0 is FATAL for vampires and demons. Maintain buffer."""
        if not self.uses_blood_points():
            return True, "not_bp_user"
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        if bp_cur is None:
            return False, "bp_unknown"
        remaining = int(bp_cur) - int(estimated_cost)
        if remaining <= self.bp_safety_buffer:
            return (
                False,
                f"bp_buffer_guard:{bp_cur}-cost({estimated_cost})={remaining}<={self.bp_safety_buffer}",
            )
        return True, "ok"

    def is_bp_critical(self) -> bool:
        if not self.uses_blood_points():
            return False
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        return bp_cur is not None and int(bp_cur) <= self.bp_safety_buffer

    def needs_early_bp_refill(self, early_pct: float = 0.40) -> bool:
        """Return True early enough that Vampire/Demon never nears fatal 0 or even safety buffer."""
        if not self.uses_blood_points():
            return False
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        bp_max = st.get("resource_max")
        if bp_cur is None:
            return False
        early_floor = self.bp_safety_buffer + 10
        if bp_max and int(bp_max) > 0:
            early_floor = max(early_floor, int(int(bp_max) * early_pct))
        return int(bp_cur) <= early_floor

    def learn_refill_methods_from_help(self, class_name: str, help_text: str) -> list[str]:
        """Extract confirmed bp/blood refill skill keywords from help text."""
        plain = strip_ansi(help_text)
        low = plain.lower()
        learned: list[str] = []
        if not any(tok in low for tok in ("blood", "bp", "restore", "drain", "absorb", "feed")):
            return learned

        # Only learn commands that actually appear in help text + match class skill or syntax
        for cand in ("absorb", "feed", "drain", "bloodlet", "siphon"):
            if re.search(rf"\b{cand}\b", low):
                self.db.upsert_class_refill_method(
                    class_name=class_name,
                    command=cand,
                    resource_type="bp",
                    source="help",
                )
                learned.append(cand)
        return learned

    def learn_refill_from_combat_line(
        self,
        class_name: Optional[str],
        plain_line: str,
        bp_delta: int = 0,
        action_used: Optional[str] = None,
    ) -> Optional[str]:
        """Learn class bp refill method directly from combat log + positive bp gain."""
        if not class_name:
            return None
        clean = strip_ansi(plain_line).strip()
        low = clean.lower()

        # Demon's `Your absorb ...` pattern from observed game logs
        if low.startswith("your absorb ") or (action_used and action_used.lower().startswith("absorb")):
            if bp_delta > 0 or low.startswith("your absorb "):
                self.db.upsert_class_refill_method(
                    class_name=class_name,
                    command="absorb",
                    resource_type="bp",
                    source="combat_log",
                    increment_success=(bp_delta > 0),
                )
                return "absorb"

        if bp_delta > 0 and action_used:
            cmd_word = action_used.strip().split()[0].lower()
            if cmd_word not in ("kill", "murder", "hit", "flee", "look", "stand", "wear", "get"):
                self.db.upsert_class_refill_method(
                    class_name=class_name,
                    command=cmd_word,
                    resource_type="bp",
                    source="combat_log",
                    increment_success=True,
                )
                return cmd_word
        return None

    def get_preferred_bp_refill_commands(self, class_name: Optional[str] = None) -> list[str]:
        st = self.db.get_character_state()
        cls = class_name or st.get("class_name")
        if not cls:
            return []
        learned = [r["command"] for r in self.db.get_class_refill_methods(cls)]
        lvl = int(st.get("level") or 1)
        cname = st.get("char_name")
        # Also include verified practised refill skills (> 0%)
        for cand in ("absorb", "feed", "drain", "bloodlet", "siphon"):
            if cand not in learned and self.db.character_has_usable_skill(
                cls, cand, lvl, char_name=cname
            ):
                learned.append(cand)
        return learned

    async def refill_bp_early(
        self,
        target_mob: Optional[str] = None,
        *,
        class_name: Optional[str] = None,
    ) -> SurvivalResult:
        """Attempt early bp refill using class-learned / skill-verified methods through CommandGate."""
        commands_tried: list[str] = []
        methods = self.get_preferred_bp_refill_commands(class_name)
        for method in methods:
            cmd = f"{method} {target_mob}".strip() if target_mob else method
            cd_key = f"survival:bp_refill:{method}"
            if self.gate.is_on_cooldown(cd_key):
                continue
            commands_tried.append(cmd)
            try:
                res = await self.gate.send(cmd, cooldown_key=cd_key)
                if res.outcome == "ok":
                    return SurvivalResult(
                        satisfied=True,
                        source_used=f"bp_refill:{method}",
                        commands_tried=commands_tried,
                        item_used=method,
                    )
            except FailedActionError:
                continue
        return SurvivalResult(
            satisfied=False,
            source_used=None,
            commands_tried=commands_tried,
            reason="no_viable_bp_refill_method",
        )

    def check_alignment_in_range(self) -> tuple[bool, Optional[str]]:
        """Rule 3: Verify character alignment stays within required race/class limits."""
        st = self.db.get_character_state()
        align = st.get("alignment")
        if align is None:
            return True, None
        try:
            align_int = int(align)
        except (TypeError, ValueError):
            return True, None
        for scope_type, scope_name in (
            ("class", st.get("class_name")),
            ("race", st.get("race")),
        ):
            if not scope_name:
                continue
            row = self.db.conn.execute(
                """
                SELECT min_align, max_align FROM alignment_rules
                WHERE scope_type = ? AND LOWER(scope_name) = LOWER(?)
                """,
                (scope_type, scope_name),
            ).fetchone()
            if row:
                lo, hi = row["min_align"], row["max_align"]
                if lo is not None and align_int < int(lo):
                    return False, f"{scope_type}:{scope_name} alignment {align_int} < min {lo}"
                if hi is not None and align_int > int(hi):
                    return False, f"{scope_type}:{scope_name} alignment {align_int} > max {hi}"
        return True, None

    # ------------------------------------------------------------------
    # Death & timed 15-minute corpse recovery race
    # ------------------------------------------------------------------
    def start_corpse_timer(
        self,
        room_vnum: Optional[int] = None,
        room_key: Optional[str] = None,
    ) -> float:
        """Rule 5: Start 15-minute corpse decay deadline."""
        now_utc = self._now_utc()
        deadline_utc = now_utc + CORPSE_RECOVERY_SECONDS
        resolved_key = room_key
        if room_vnum is not None and int(room_vnum) < 1_000_000_000:
            m_rk = re.match(r"^(-?\d+)::", str(room_key or ""))
            if (not room_key) or (m_rk and int(m_rk.group(1)) != int(room_vnum)):
                rm_row = self.db.resolve_room_for_vnum(int(room_vnum)) if hasattr(self.db, "resolve_room_for_vnum") else None
                if rm_row:
                    resolved_key = str(rm_row["room_key"])
                else:
                    area_cur = (self.db.get_character_state() or {}).get("room_area") or "Unknown Area"
                    resolved_key = f"{int(room_vnum)}::Unknown::{area_cur}"
        self.db.set_kv(
            "corpse_recovery",
            {
                "active": True,
                "death_utc": now_utc,
                "deadline_utc": deadline_utc,
                "room_vnum": room_vnum,
                "room_key": resolved_key,
            },
        )
        return deadline_utc

    def corpse_time_remaining(self) -> Optional[float]:
        info = self.db.get_kv("corpse_recovery")
        if not info or not isinstance(info, dict) or not info.get("active"):
            return None
        deadline_utc = _valid_utc_epoch(info.get("deadline_utc"))
        if deadline_utc is None:
            # Legacy monotonic-only record (e.g. deadline_clock) or corrupt/ambiguous entry:
            # never interpret monotonic clock across restarts or extend recovery deadline.
            return 0.0
        now_utc = self._now_utc()
        death_utc = _valid_utc_epoch(info.get("death_utc"))
        if death_utc is not None:
            deadline_utc = min(deadline_utc, death_utc + CORPSE_RECOVERY_SECONDS)
        rem = max(0.0, deadline_utc - now_utc)
        return min(rem, CORPSE_RECOVERY_SECONDS)

    def clear_corpse_timer(self) -> None:
        self.db.set_kv("corpse_recovery", {"active": False})

    async def ensure_corpse_recovery_helps(self) -> dict[str, Optional[str]]:
        """Rule 2: Read `help recall` and `help supplicate` first before using them."""
        helps: dict[str, Optional[str]] = {}
        for topic in ("recall", "supplicate"):
            body = self.db.get_help_topic_body(topic)
            if body is None and not self.gate.is_on_cooldown(f"survival:help:{topic}"):
                try:
                    res = await self.gate.send(
                        f"help {topic}", cooldown_key=f"survival:help:{topic}"
                    )
                    if res.outcome == "ok" and res.lines:
                        raw = "\n".join(res.lines)
                        body = "\n".join(strip_ansi(l) for l in res.lines)
                        self.db.save_command_capture(f"help {topic}", raw, body)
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
            helps[topic] = body
        return helps

    @staticmethod
    def help_allows_recall_selection(help_recall_text: Optional[str]) -> bool:
        if not help_recall_text:
            return False
        low = help_recall_text.lower()
        return any(
            hint in low
            for hint in ("recall set", "recall <", "select", "choose", "multiple", "sanctuary", "city")
        )

    def select_nearest_recall_point(
        self,
        hunt_room_key: str,
        recall_points: dict[str, str],
        help_recall_text: Optional[str] = None,
    ) -> Optional[tuple[str, str, int]]:
        """Pick the verified recall point (tag, room_key, distance) closest to hunting zone."""
        if not recall_points:
            return None
        body = help_recall_text if help_recall_text is not None else self.db.get_help_topic_body("recall")
        if not self.help_allows_recall_selection(body):
            first_tag, first_room = next(iter(recall_points.items()))
            return (first_tag, first_room, 0)

        best: Optional[tuple[str, str, int]] = None
        char_lvl = self._char_level_for_path()
        now_utc = self._now_utc()
        for tag, r_key in recall_points.items():
            path = find_shortest_path(
                self.db,
                r_key,
                hunt_room_key,
                avoid_dangerous=True,
                char_level=char_lvl,
                now_utc=now_utc,
            )
            if path is None:
                continue
            dist = len(path)
            if best is None or dist < best[2]:
                best = (tag, r_key, dist)
        return best

    def _is_at_recall_hub(self, cur_key: Optional[str]) -> bool:
        if not cur_key:
            return False
        explicit_hub = self.db.get_kv("recall_room_key")
        if explicit_hub and cur_key == explicit_hub:
            return True
        rm = self.db.get_room(cur_key)
        return bool(rm and int(rm.get("is_hub_room") or 0) == 1)

    async def _step_out_of_norecall_area(
        self,
        start_key: str,
        restricted_area: Optional[str],
        *,
        mapper: Optional[Any] = None,
        max_steps: int = 6,
    ) -> tuple[int, Optional[str]]:
        """Walk out of a norecall room/area toward an adjacent recallable area."""
        cur_key = start_key
        steps_done = 0
        eff_mapper = mapper or self.mapper
        char_lvl = self._char_level_for_path()
        now_utc = self._now_utc()

        # First look for a direct verified safe path to any room in a non-restricted area
        adj, meta = self.db.get_verified_adjacency()
        target_key: Optional[str] = None
        for r_key, r_meta in meta.items():
            r_area = str(r_meta.get("area") or "").strip().lower()
            if restricted_area and r_area == restricted_area.strip().lower():
                continue
            if str(r_meta.get("recall_policy") or "unknown").lower() == "restricted":
                continue
            if r_meta.get("dangerous") or r_meta.get("aggro_on_entry"):
                continue
            target_key = r_key
            break

        if target_key is not None:
            path = find_shortest_path(
                self.db,
                cur_key,
                target_key,
                avoid_dangerous=True,
                char_level=char_lvl,
                now_utc=now_utc,
                escape=True,
            )
            if path:
                for idx, (direction, nxt_key) in enumerate(path[:max_steps]):
                    if hasattr(self.gate, "is_stopped") and self.gate.is_stopped():
                        break
                    if eff_mapper is not None and hasattr(eff_mapper, "step_move"):
                        ok_m, moved_key = await eff_mapper.step_move(direction, expected_to_key=nxt_key)
                    else:
                        try:
                            mres = await self.gate.send(direction, cooldown_key=f"survival:norecall_step:{idx}:{direction}")
                            ok_m = mres.outcome == "ok"
                            moved_key = nxt_key if ok_m else cur_key
                        except FailedActionError:
                            ok_m, moved_key = False, cur_key
                    if not ok_m or not moved_key or moved_key == cur_key:
                        break
                    steps_done += 1
                    cur_key = moved_key
                    rm = self.db.get_room(cur_key)
                    if rm and restricted_area and str(rm.get("area") or "").strip().lower() != restricted_area.strip().lower():
                        return steps_done, cur_key
                return steps_done, cur_key

        # Fallback: take first unblocked non-dangerous verified or open exit
        for step_idx in range(max_steps):
            if hasattr(self.gate, "is_stopped") and self.gate.is_stopped():
                break
            exits = self.db.get_room_exits(cur_key)
            chosen_ex: Optional[dict[str, Any]] = None
            for ex in exits:
                if ex.get("is_permanent") or ex.get("is_locked") or ex.get("blocked_reason"):
                    continue
                if ex.get("to_room_key"):
                    rm_to = self.db.get_room(ex["to_room_key"])
                    if rm_to and (rm_to.get("dangerous") or rm_to.get("aggro_on_entry")):
                        continue
                chosen_ex = ex
                break
            if chosen_ex is None:
                break
            direction = str(chosen_ex["direction"])
            nxt_key = chosen_ex.get("to_room_key")
            if eff_mapper is not None and hasattr(eff_mapper, "step_move"):
                ok_m, moved_key = await eff_mapper.step_move(direction, expected_to_key=nxt_key)
            else:
                try:
                    mres = await self.gate.send(direction, cooldown_key=f"survival:norecall_step:{step_idx}:{direction}")
                    ok_m = mres.outcome == "ok"
                    moved_key = nxt_key if ok_m else cur_key
                except FailedActionError:
                    break
            if not ok_m or not moved_key or moved_key == cur_key:
                break
            steps_done += 1
            cur_key = moved_key
            rm = self.db.get_room(cur_key)
            if rm and restricted_area and str(rm.get("area") or "").strip().lower() != restricted_area.strip().lower():
                break
        return steps_done, cur_key

    def _record_recall_escape_with_readiness(self, origin_area: Optional[str]) -> None:
        if not origin_area or self.area_readiness is None:
            return
        st_after = self.db.get_character_state()
        dest_area = st_after.get("room_area")
        dest_rk = st_after.get("room_key")
        if dest_area and str(dest_area).strip().lower() == str(origin_area).strip().lower():
            return
        if hasattr(self.area_readiness, "record_verified_area_escape"):
            try:
                self.area_readiness.record_verified_area_escape(
                    str(origin_area),
                    method="recall",
                )
            except Exception:
                pass

    async def step_away_after_flee(
        self,
        fled_from_room_key: Optional[str] = None,
        *,
        mapper: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Take one safe step away from `fled_from_room_key` before reciting recall or resting (Cartobot step_away)."""
        st = self.db.get_character_state()
        if st.get("in_combat"):
            return {"stepped": False, "reason": "in_combat"}
        cur_key = st.get("room_key")
        if not cur_key:
            return {"stepped": False, "reason": "unknown_room"}
        avoid_key = fled_from_room_key or self.db.get_kv("last_fled_from_room_key")
        exits = self.db.get_room_exits(cur_key)
        candidates: list[dict[str, Any]] = []
        for ex in exits:
            if ex.get("is_locked") or ex.get("blocked_reason"):
                continue
            nxt = ex.get("to_room_key")
            if avoid_key and nxt == avoid_key:
                continue
            if nxt:
                rm_to = self.db.get_room(nxt)
                if rm_to and (rm_to.get("dangerous") or rm_to.get("aggro_on_entry")):
                    continue
            candidates.append(ex)
        if not candidates:
            return {"stepped": False, "reason": "no_safe_away_exit"}

        # Prefer exits leading to verified rooms furthest from avoided room
        candidates.sort(key=lambda e: (0 if e.get("to_room_key") else 1, str(e.get("direction") or "")))
        ex = candidates[0]
        direction = str(ex["direction"])
        nxt_key = ex.get("to_room_key")
        eff_mapper = mapper or self.mapper
        ok_m = False
        moved_key = cur_key
        if eff_mapper is not None and hasattr(eff_mapper, "step_move"):
            ok_m, moved_key = await eff_mapper.step_move(direction, expected_to_key=nxt_key)
        else:
            try:
                mres = await self.gate.send(direction, cooldown_key=f"survival:step_away:{direction}")
                ok_m = mres.outcome == "ok" and self._move_lines_confirmed(mres.lines)
                if ok_m and nxt_key:
                    rm_to = self.db.get_room(nxt_key)
                    if rm_to:
                        self.db.update_character_vitals(
                            room_key=nxt_key,
                            room_vnum=rm_to.get("vnum"),
                            room_title=rm_to.get("title"),
                            room_area=rm_to.get("area"),
                        )
                    moved_key = nxt_key
            except FailedActionError:
                ok_m = False
        st_after = self.db.get_character_state()
        return {
            "stepped": bool(ok_m),
            "direction": direction if ok_m else None,
            "room_key": moved_key,
            "caught_in_combat": bool(st_after.get("in_combat")),
        }

    async def attempt_recall_escape(
        self,
        *,
        cooldown_key: str = "survival:recall",
        allow_plain_recall: bool = True,
        mapper: Optional[Any] = None,
        step_out_on_norecall: bool = True,
        skip_if_at_hub: bool = True,
        underwater: bool = False,
        fled_from_room_key: Optional[str] = None,
        step_away_before_scroll: bool = True,
        _recursion_depth: int = 0,
    ) -> dict[str, Any]:
        """Try `recall`, unlocked `word of recall`, or recall book, with hub no-op, underwater scroll priority, & norecall step-out."""
        st = self.db.get_character_state()
        cur_key = st.get("room_key")
        cur_room = self.db.get_room(cur_key) if cur_key else None
        cur_area = (cur_room.get("area") if cur_room else None) or st.get("room_area")

        if skip_if_at_hub and self._is_at_recall_hub(cur_key):
            return {
                "recalled": True,
                "already_at_hub": True,
                "command": None,
                "method": "noop_at_hub",
                "lines": [],
                "reason": "already_at_recall_room",
            }

        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        norecall_phrases = (
            "nothing seems to happen",
            "nothing happens",
            "no recall",
            "cannot recall from here",
            "can't recall from here",
            "magic here prevents",
            "anti-magic",
        )
        failure_phrases = (
            "lost your concentration",
            "you failed",
            "you can't",
            "you cannot",
            "not enough",
            "haven't learned",
            "don't know",
            "huh?",
        ) + norecall_phrases

        last_reason: Optional[str] = None
        if (
            underwater
            and not st.get("in_combat")
            and self.supplies is not None
            and hasattr(self.supplies, "has_verified_recall_book")
            and self.supplies.has_verified_recall_book() is not None
        ):
            book_res = await self.supplies.use_recall_book()
            if book_res.get("used"):
                self._record_recall_escape_with_readiness(cur_area)
                return {
                    "recalled": True,
                    "command": book_res.get("command"),
                    "method": "recall_book",
                    "lines": book_res.get("lines") or [],
                    "dropped": bool(book_res.get("dropped")),
                    "underwater_priority": True,
                    "reason": "recall_book",
                }
            last_reason = str(book_res.get("reason") or "underwater_recall_book_failed")

        # If area is already known norecall, step out first instead of wasting recall
        area_row = self.db.get_area(str(cur_area)) if cur_area else None
        if (
            step_out_on_norecall
            and _recursion_depth == 0
            and area_row
            and str(area_row.get("recall_policy") or "").lower() == "restricted"
            and cur_key
        ):
            steps_out, new_key = await self._step_out_of_norecall_area(
                cur_key, str(cur_area), mapper=mapper
            )
            if steps_out > 0 and new_key and new_key != cur_key:
                res_after = await self.attempt_recall_escape(
                    cooldown_key=f"{cooldown_key}:after_step_out",
                    allow_plain_recall=allow_plain_recall,
                    mapper=mapper,
                    step_out_on_norecall=False,
                    skip_if_at_hub=skip_if_at_hub,
                    underwater=False,
                    _recursion_depth=1,
                )
                res_after["norecall_detected"] = True
                res_after["stepped_out_steps"] = steps_out
                return res_after

        norecall_hit = False
        plain_recall_sets_only = bool(self.db.get_kv("plain_recall_sets_point_only"))

        if allow_plain_recall and not plain_recall_sets_only and not self.gate.is_on_cooldown(cooldown_key):
            try:
                rres = await self.gate.send("recall", cooldown_key=cooldown_key)
                plain_lines = [strip_ansi(l) for l in (rres.lines or [])]
                joined = "\n".join(plain_lines).lower()
                if any(p in joined for p in norecall_phrases):
                    norecall_hit = True
                    last_reason = "norecall_area"
                elif any(p in joined for p in RECALL_MENU_ONLY_PHRASES):
                    self.db.set_kv("plain_recall_sets_point_only", True)
                    for pl in plain_lines:
                        m_set = re.search(r"Recall point set to:\s*(.+?)\.?\s*$", pl, re.IGNORECASE)
                        if m_set and not self.db.get_kv("recall_choice"):
                            self.db.set_kv(
                                "recall_choice",
                                {"option": m_set.group(1).strip(), "command": "recall"},
                            )
                    self.db.upsert_process_lesson(
                        domain="survival",
                        scope="global",
                        lesson_key="plain_recall_sets_point_only",
                        trigger_condition="bare_recall_prints_location_menu_without_teleport",
                        action={"type": "use_word_of_recall_or_recall_book"},
                        wins_delta=1,
                        evidence={"room_key": cur_key, "area": cur_area},
                    )
                    last_reason = "recall_sets_point_only"
                elif rres.outcome == "ok" and not any(p in joined for p in failure_phrases):
                    self._record_recall_escape_with_readiness(cur_area)
                    return {
                        "recalled": True,
                        "command": "recall",
                        "method": "recall",
                        "lines": rres.lines,
                        "reason": "ok",
                    }
                else:
                    last_reason = rres.failure_reason or joined[:120] or "recall_failed"
            except FailedActionError as exc:
                last_reason = str(exc)

        if not norecall_hit and self.db.character_has_usable_skill(
            cls, "word of recall", lvl, char_name=st.get("char_name")
        ):
            wor_cd = f"{cooldown_key}:word_of_recall"
            bp_ok, bp_why = self.can_spend_bp(2)
            if bp_ok and not self.gate.is_on_cooldown(wor_cd):
                try:
                    wres = await self.gate.send("cast 'word of recall'", cooldown_key=wor_cd)
                    joined = "\n".join(strip_ansi(l) for l in wres.lines).lower()
                    if any(p in joined for p in norecall_phrases):
                        norecall_hit = True
                        last_reason = "norecall_area"
                    elif wres.outcome == "ok" and not any(p in joined for p in failure_phrases):
                        self._record_recall_escape_with_readiness(cur_area)
                        return {
                            "recalled": True,
                            "command": "cast 'word of recall'",
                            "method": "word_of_recall",
                            "lines": wres.lines,
                            "reason": "ok",
                        }
                    else:
                        last_reason = wres.failure_reason or joined[:120] or "word_of_recall_failed"
                except FailedActionError as exc:
                    last_reason = str(exc)
            elif not bp_ok:
                last_reason = bp_why

        if norecall_hit:
            if cur_area:
                self.db.update_area_safety(str(cur_area), recall_policy="restricted")
            self.db.upsert_process_lesson(
                domain="survival",
                scope=f"area:{str(cur_area or 'unknown').lower()}",
                lesson_key=f"norecall_trap::{str(cur_area or 'unknown').lower()}",
                trigger_condition="recall_produced_nothing_happens_in_area",
                action={"type": "mark_area_norecall_and_step_out", "area": cur_area},
                wins_delta=1,
                evidence={"room_key": cur_key, "area": cur_area},
            )
            if step_out_on_norecall and _recursion_depth == 0 and cur_key:
                steps_out, new_key = await self._step_out_of_norecall_area(
                    cur_key, str(cur_area) if cur_area else None, mapper=mapper
                )
                if steps_out > 0 and new_key and new_key != cur_key:
                    res_after = await self.attempt_recall_escape(
                        cooldown_key=f"{cooldown_key}:after_norecall",
                        allow_plain_recall=allow_plain_recall,
                        mapper=mapper,
                        step_out_on_norecall=False,
                        skip_if_at_hub=skip_if_at_hub,
                        underwater=False,
                        _recursion_depth=1,
                    )
                    res_after["norecall_detected"] = True
                    res_after["stepped_out_steps"] = steps_out
                    return res_after

        rec_book = (
            self.supplies.has_verified_recall_book()
            if (self.supplies is not None and hasattr(self.supplies, "has_verified_recall_book"))
            else None
        )
        if not underwater and not norecall_hit and rec_book is not None:
            st_pre_scroll = self.db.get_character_state()
            is_scroll_recite = (
                str(rec_book.get("use_verb") or "").strip().lower() == "recite"
                or str(rec_book.get("kind") or "").strip().lower() == "scroll"
            )
            if is_scroll_recite and st_pre_scroll.get("in_combat"):
                last_reason = "no_recall_scroll_in_combat"
            else:
                if (
                    step_away_before_scroll
                    and fled_from_room_key
                    and _recursion_depth == 0
                    and not st_pre_scroll.get("in_combat")
                ):
                    step_res = await self.step_away_after_flee(fled_from_room_key, mapper=mapper)
                    if step_res.get("caught_in_combat"):
                        return {
                            "recalled": False,
                            "norecall_detected": norecall_hit,
                            "command": None,
                            "method": None,
                            "lines": [],
                            "reason": "caught_in_combat_during_step_away",
                        }
                book_res = await self.supplies.use_recall_book()
                if book_res.get("used"):
                    self._record_recall_escape_with_readiness(cur_area)
                    return {
                        "recalled": True,
                        "command": book_res.get("command"),
                        "method": "recall_book",
                        "lines": book_res.get("lines") or [],
                        "dropped": bool(book_res.get("dropped")),
                        "reason": "recall_book",
                    }
                last_reason = str(book_res.get("reason") or last_reason or "recall_book_failed")

        return {
            "recalled": False,
            "norecall_detected": norecall_hit,
            "command": None,
            "method": None,
            "lines": [],
            "reason": last_reason or "no_recall_method_available",
        }

    @staticmethod
    def _supplicate_command_from_help(help_supplicate_text: Optional[str]) -> Optional[str]:
        if not help_supplicate_text:
            return None
        low = help_supplicate_text.lower()
        if "supplicate corpse" in low or "corpse" in low:
            return "supplicate corpse"
        if "supplicate" in low:
            return "supplicate"
        return None

    def is_corpse_unrecoverable(self, death_room_key: Optional[str]) -> tuple[bool, Optional[str]]:
        """Return (True, reason) when corpse is in/adjacent to Ankheg or entry-aggro hazard."""
        if not death_room_key:
            return False, None
        room = self.db.get_room(death_room_key)
        if room:
            mob_low = str(room.get("aggro_mob_name") or "").lower()
            reason_low = str(room.get("danger_reason") or "").lower()
            if room.get("aggro_on_entry") or "ankheg" in mob_low or "ankheg" in reason_low:
                return True, f"unrecoverable_hazard:{room.get('aggro_mob_name') or room.get('danger_reason') or death_room_key}"
        if self.db.is_yigos_room(death_room_key):
            return True, "unrecoverable_yigos_adjacent_to_ankheg"
        adj = self.db.is_room_adjacent_to_danger(death_room_key)
        if adj is not None:
            adj_mob = str(adj.get("aggro_mob_name") or "").lower()
            adj_why = str(adj.get("danger_reason") or "").lower()
            if adj.get("aggro_on_entry") or "ankheg" in adj_mob or "ankheg" in adj_why:
                return True, f"unrecoverable_adjacent_hazard:{adj.get('aggro_mob_name') or adj.get('danger_reason')}"
        return False, None

    def corpse_run_cost(
        self,
        death_room_key: str,
        recall_room_key: str,
        *,
        help_supplicate_text: Optional[str] = None,
    ) -> float:
        """Estimate corpse-run cost in seconds, or math.inf for unrecoverable hazards without supplication."""
        sup_text = (
            help_supplicate_text
            if help_supplicate_text is not None
            else self.db.get_help_topic_body("supplicate")
        )
        unrec, _ = self.is_corpse_unrecoverable(death_room_key)
        if unrec:
            if self._supplicate_command_from_help(sup_text) is None:
                return math.inf
            return 0.0
        if death_room_key == recall_room_key:
            return 0.0
        char_lvl = self._char_level_for_path()
        now_utc = self._now_utc()
        safe_path = find_shortest_path(
            self.db,
            recall_room_key,
            death_room_key,
            avoid_dangerous=True,
            char_level=char_lvl,
            now_utc=now_utc,
        )
        if safe_path is not None:
            return float(len(safe_path)) * 3.0
        unsafe_path = find_shortest_path(
            self.db,
            recall_room_key,
            death_room_key,
            avoid_dangerous=False,
            char_level=char_lvl,
            now_utc=now_utc,
        )
        if unsafe_path is not None:
            return float(len(unsafe_path)) * 3.0
        return math.inf

    async def recover_corpse(
        self,
        death_room_key: str,
        recall_room_key: str,
        *,
        mapper: Optional[Any] = None,
        recall_points: Optional[dict[str, str]] = None,
        short_time_threshold_sec: float = 180.0,
    ) -> dict[str, Any]:
        """Execute timed corpse recovery race via shortest verified path or deity supplication."""
        start_clock = self._clock()
        helps = await self.ensure_corpse_recovery_helps()
        remaining = self.corpse_time_remaining()
        st = self.db.get_character_state()
        death_room = self.db.get_room(death_room_key)
        death_vnum = death_room["vnum"] if death_room else st.get("room_vnum")

        if remaining is not None and remaining <= 0.0:
            self.clear_corpse_timer()
            self.db.record_corpse_recovery_log(
                death_room_vnum=death_vnum,
                death_room_key=death_room_key,
                recall_vnum=None,
                method="none",
                path_steps=0,
                elapsed_sec=0.0,
                outcome="expired",
                notes="Corpse timer already expired before recovery started.",
            )
            return {
                "outcome": "expired",
                "recovered": False,
                "method": "none",
                "steps": 0,
                "reason": "expired",
            }

        # Select nearest recall point if multiple are supported by `help recall`
        selected_recall_tag: Optional[str] = None
        chosen_recall_key = recall_room_key
        if recall_points:
            sel = self.select_nearest_recall_point(
                death_room_key, recall_points, helps.get("recall")
            )
            if sel:
                selected_recall_tag, chosen_recall_key, _ = sel

        recall_room = self.db.get_room(chosen_recall_key)
        recall_vnum = recall_room["vnum"] if recall_room else None

        char_lvl = self._char_level_for_path(st)
        now_utc = self._now_utc()
        safe_path = find_shortest_path(
            self.db,
            chosen_recall_key,
            death_room_key,
            avoid_dangerous=True,
            char_level=char_lvl,
            now_utc=now_utc,
        )
        unsafe_path = (
            safe_path
            if safe_path is not None
            else find_shortest_path(
                self.db,
                chosen_recall_key,
                death_room_key,
                avoid_dangerous=False,
                char_level=char_lvl,
                now_utc=now_utc,
            )
        )

        path_blocked_or_dangerous = safe_path is None
        time_is_short = remaining is not None and remaining < short_time_threshold_sec
        supplicate_cmd = self._supplicate_command_from_help(helps.get("supplicate"))
        unrec, unrec_reason = self.is_corpse_unrecoverable(death_room_key)

        # Use deity supplication when path is blocked, dangerous, unrecoverable, or time is short
        if (unrec or path_blocked_or_dangerous or time_is_short) and supplicate_cmd:
            try:
                sres = await self.gate.send(supplicate_cmd, cooldown_key="survival:supplicate")
                if sres.outcome == "ok":
                    await self.gate.send("get all corpse", cooldown_key="survival:get_corpse")
                    await self.gate.send("wear all", cooldown_key="survival:wear_all")
                    self.clear_corpse_timer()
                    elapsed = max(0.0, self._clock() - start_clock)
                    self.db.record_corpse_recovery_log(
                        death_room_vnum=death_vnum,
                        death_room_key=death_room_key,
                        recall_vnum=recall_vnum,
                        method="supplicate",
                        path_steps=0,
                        elapsed_sec=elapsed,
                        outcome="recovered",
                        notes=f"Used '{supplicate_cmd}' (unrec={unrec}, blocked={path_blocked_or_dangerous}, short_time={time_is_short})",
                    )
                    return {"outcome": "recovered", "method": "supplicate", "steps": 0, "command": supplicate_cmd}
            except FailedActionError:
                pass

        if unrec:
            elapsed = max(0.0, self._clock() - start_clock)
            self.clear_corpse_timer()
            self.db.record_corpse_recovery_log(
                death_room_vnum=death_vnum,
                death_room_key=death_room_key,
                recall_vnum=recall_vnum,
                method="none",
                path_steps=0,
                elapsed_sec=elapsed,
                outcome="unrecoverable",
                notes=f"Unrecoverable corpse hazard ({unrec_reason}) and supplication unavailable; skipping walk.",
            )
            return {
                "outcome": "unrecoverable",
                "recovered": False,
                "unrecoverable": True,
                "method": "none",
                "steps": 0,
                "reason": unrec_reason,
            }

        # Otherwise walk shortest verified path from chosen recall point
        chosen_path = safe_path if safe_path is not None else unsafe_path
        if chosen_path is None:
            elapsed = max(0.0, self._clock() - start_clock)
            self.db.record_corpse_recovery_log(
                death_room_vnum=death_vnum,
                death_room_key=death_room_key,
                recall_vnum=recall_vnum,
                method="path",
                path_steps=0,
                elapsed_sec=elapsed,
                outcome="failed",
                notes="No verified path from recall point to death room and supplication unavailable.",
            )
            return {"outcome": "failed", "method": "path", "steps": 0, "reason": "no_path"}

        if selected_recall_tag and self.help_allows_recall_selection(helps.get("recall")):
            try:
                await self.gate.send(f"recall {selected_recall_tag}", cooldown_key="survival:recall_select")
            except FailedActionError:
                pass

        steps_done = 0
        for direction, dest_key in chosen_path:
            if mapper is not None:
                ok, _ = await mapper.step_move(direction, expected_to_key=dest_key)
                if not ok:
                    elapsed = max(0.0, self._clock() - start_clock)
                    self.db.record_corpse_recovery_log(
                        death_room_vnum=death_vnum,
                        death_room_key=death_room_key,
                        recall_vnum=recall_vnum,
                        method="path",
                        path_steps=steps_done,
                        elapsed_sec=elapsed,
                        outcome="failed",
                        notes=f"Step '{direction}' toward {dest_key} failed during corpse run.",
                    )
                    return {"outcome": "failed", "method": "path", "steps": steps_done}
            else:
                res = await self.gate.send(direction, cooldown_key=f"survival:corpse_move:{direction}:{steps_done}")
                if res.outcome != "ok":
                    elapsed = max(0.0, self._clock() - start_clock)
                    self.db.record_corpse_recovery_log(
                        death_room_vnum=death_vnum,
                        death_room_key=death_room_key,
                        recall_vnum=recall_vnum,
                        method="path",
                        path_steps=steps_done,
                        elapsed_sec=elapsed,
                        outcome="failed",
                        notes=f"Move '{direction}' failed: {res.failure_reason}",
                    )
                    return {"outcome": "failed", "method": "path", "steps": steps_done}
            steps_done += 1

        try:
            loot_res = await self.gate.send("get all corpse", cooldown_key="survival:get_corpse")
            await self.gate.send("wear all", cooldown_key="survival:wear_all")
            recovered_ok = loot_res.outcome == "ok"
        except FailedActionError:
            recovered_ok = False

        elapsed = max(0.0, self._clock() - start_clock)
        outcome = "recovered" if recovered_ok else "failed"
        if recovered_ok:
            self.clear_corpse_timer()
        self.db.record_corpse_recovery_log(
            death_room_vnum=death_vnum,
            death_room_key=death_room_key,
            recall_vnum=recall_vnum,
            method="path",
            path_steps=steps_done,
            elapsed_sec=elapsed,
            outcome=outcome,
            notes=f"Walked {steps_done} verified steps from {chosen_recall_key}",
        )
        return {"outcome": outcome, "method": "path", "steps": steps_done, "recall_room_key": chosen_recall_key}

    # ------------------------------------------------------------------
    # Efficiency Part 1: Partial Rest Policy & Regeneration Rooms
    # ------------------------------------------------------------------
    def learn_regen_rooms_from_help(self) -> list[dict[str, Any]]:
        """Extract regeneration rooms from help topics (e.g. `help start`: Magical Room sw of Hilorex)."""
        topics = self.db.get_all_help_topics_with_body()
        learned: list[dict[str, Any]] = []
        seen_titles: set[str] = set()

        room_phrase_re = re.compile(
            r"\b(?:[Tt]he\s+|[Aa]n?\s+)?([A-Z][A-Za-z0-9' -]{1,36}\s+(?:Room|Chamber|Sanctuary|Shrine|Altar|Spring|Grove|Hall|Fountain))\b(?:\s+((?:north|south|east|west|northeast|northwest|southeast|southwest|up|down)(?:east|west)?\s+of\s+[A-Z][A-Za-z0-9' -]{2,30}))?",
        )

        for t in topics:
            body = t.get("body_plain") or ""
            if not body:
                continue
            for raw_line in body.splitlines():
                line = strip_ansi(raw_line).strip()
                low = line.lower()
                if not any(k in low for k in ("regenerat", "regen", "mana much faster", "heal faster", "recover faster")):
                    continue
                res_type = "all"
                has_mana = any(k in low for k in ("mana", "psi", "spell"))
                has_hp = any(k in low for k in ("hp", "hitpoint", "health", "wound"))
                if has_mana and not has_hp:
                    res_type = "mana"
                elif has_hp and not has_mana:
                    res_type = "hp"

                mult = 2.0 if any(w in low for w in ("much faster", "rapidly", "double", "2x")) else 1.5
                matches = list(room_phrase_re.finditer(line))
                for m in matches:
                    title = m.group(1).strip()
                    location_hint = (m.group(2) or "").strip()
                    if title.lower() in seen_titles:
                        continue
                    seen_titles.add(title.lower())

                    # Match existing mapped room by title if already visited
                    db_room = self.db.conn.execute(
                        "SELECT room_key, area, title FROM rooms WHERE LOWER(title) = LOWER(?) LIMIT 1",
                        (title,),
                    ).fetchone()
                    if db_room:
                        r_key = db_room["room_key"]
                        r_area = db_room["area"]
                    else:
                        slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
                        r_key = f"help::{slug}"
                        r_area = location_hint or None

                    self.db.upsert_regen_room(
                        room_key=r_key,
                        area=r_area,
                        room_title=title,
                        resource_type=res_type,
                        regen_multiplier=mult,
                        source="help",
                        notes=f"From help {t['primary_keyword']}: {line}",
                    )
                    learned.append(
                        {
                            "room_key": r_key,
                            "room_title": title,
                            "area": r_area,
                            "resource_type": res_type,
                            "regen_multiplier": mult,
                            "location_hint": location_hint,
                        }
                    )
        return learned

    def record_regen_tick(
        self,
        room_key: Optional[str],
        *,
        hp_gain: int = 0,
        resource_gain: int = 0,
        elapsed_sec: float = 1.0,
        resource_type: str = "mana",
        area: Optional[str] = None,
        room_title: Optional[str] = None,
    ) -> Optional[dict[str, float]]:
        """Track observed regeneration rate in a room and promote fast regen rooms."""
        if not room_key or elapsed_sec <= 0.0:
            return None
        hp_rate = max(0.0, float(hp_gain) / float(elapsed_sec))
        res_rate = max(0.0, float(resource_gain) / float(elapsed_sec))
        if hp_rate <= 0.0 and res_rate <= 0.0:
            return None

        # Standard tick baseline ~ 1.0-2.0/sec when resting; promote noticeably faster rooms
        best_rate = max(hp_rate, res_rate)
        if best_rate >= 2.5:
            mult = round(min(4.0, max(1.25, best_rate / 2.0)), 2)
            r_type = "all" if (hp_rate >= 2.5 and res_rate >= 2.5) else (
                "hp" if hp_rate > res_rate else resource_type
            )
            self.db.upsert_regen_room(
                room_key=room_key,
                area=area,
                room_title=room_title,
                resource_type=r_type,
                regen_multiplier=mult,
                observed_hp_rate=round(hp_rate, 3),
                observed_res_rate=round(res_rate, 3),
                source="observed",
                notes=f"Observed regen hp/s={hp_rate:.2f}, res/s={res_rate:.2f}",
            )
        return {"hp_rate": hp_rate, "res_rate": res_rate}

    def find_best_regen_room(
        self,
        current_room_key: Optional[str] = None,
        *,
        resource_type: Optional[str] = None,
        max_steps: int = 12,
    ) -> Optional[dict[str, Any]]:
        """Find best reachable regen room (preferring visited DB rooms with verified paths)."""
        rooms = self.db.get_regen_rooms(resource_type=resource_type)
        if not rooms:
            return None

        cur_key = current_room_key or self.db.get_character_state().get("room_key")
        best_choice: Optional[dict[str, Any]] = None
        best_score = -1e9

        for rr in rooms:
            r_key = rr["room_key"]
            # Link help:: placeholder if real room was visited later
            if r_key.startswith("help::") and rr.get("room_title"):
                matched = self.db.conn.execute(
                    "SELECT room_key, area, title FROM rooms WHERE LOWER(title) = LOWER(?) LIMIT 1",
                    (rr["room_title"],),
                ).fetchone()
                if matched:
                    r_key = matched["room_key"]
                    self.db.upsert_regen_room(
                        room_key=r_key,
                        area=matched["area"],
                        room_title=matched["title"],
                        resource_type=rr["resource_type"],
                        regen_multiplier=float(rr["regen_multiplier"]),
                        observed_hp_rate=float(rr.get("observed_hp_rate") or 0.0),
                        observed_res_rate=float(rr.get("observed_res_rate") or 0.0),
                        source=rr.get("source") or "help",
                        notes=rr.get("notes"),
                    )
                else:
                    continue

            if cur_key and r_key == cur_key:
                dist = 0
                path: list[tuple[str, str]] = []
            elif cur_key:
                found = find_shortest_path(
                    self.db,
                    cur_key,
                    r_key,
                    avoid_dangerous=True,
                    char_level=self._char_level_for_path(),
                    now_utc=self._now_utc(),
                )
                if found is None or len(found) > max_steps:
                    continue
                path = found
                dist = len(found)
            else:
                continue

            score = float(rr["regen_multiplier"]) * 10.0 + float(rr.get("observed_res_rate") or 0.0) - (dist * 1.25)
            if score > best_score:
                best_score = score
                best_choice = {
                    **rr,
                    "room_key": r_key,
                    "path": path,
                    "steps": dist,
                    "score": round(score, 2),
                }
        return best_choice

    def compute_rest_threshold(self, target_mob: Optional[str] = None) -> dict[str, Any]:
        """Compute minimum HP and resource needed for the next fight (never rest needlessly to 100%)."""
        st = self.db.get_character_state()
        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        res_cur = st.get("resource_cur")
        res_max = st.get("resource_max")
        res_type = (st.get("resource_type") or "mana").lower()
        char_key = str(st.get("char_name") or "").strip().lower()
        class_key = str(st.get("class_name") or "").strip().lower()

        if hp_cur is None or not hp_max or int(hp_max) <= 0:
            return {
                "needs_rest": False,
                "target_hp": 0,
                "target_res": 0,
                "hp_cur": int(hp_cur or 0),
                "hp_max": int(hp_max or 0),
                "res_cur": int(res_cur or 0),
                "res_max": int(res_max or 0),
                "reason": "vitals_unknown",
            }

        hp_cur_i = int(hp_cur)
        hp_max_i = int(hp_max)
        res_cur_i = int(res_cur or 0)
        res_max_i = int(res_max or 0)

        # Estimate damage & resource cost from clean/legacy mob_encounters first, falling back to combat_logs
        dmg_samples: list[float] = []
        res_samples: list[float] = []
        has_encounter_dmgs = False

        if target_mob:
            enc_rows = [
                r
                for r in self.db.get_mob_encounters(target_mob.strip(), limit=25)
                if str(r.get("outcome") or "").strip().lower() == "victory"
            ]
            if enc_rows:
                has_encounter_dmgs = True
                clean_dmgs: list[float] = []
                legacy_dmgs: list[float] = []
                confounded_cnt = 0
                for r in enc_rows:
                    mc = r.get("measurement_confidence")
                    if mc is not None and str(mc).strip() != "":
                        mc_str = str(mc).strip().lower()
                        if mc_str in ("clean", "partial") and r.get("clean_damage_taken") is not None:
                            clean_dmgs.append(float(r["clean_damage_taken"]))
                        elif mc_str in ("confounded", "unmeasured"):
                            confounded_cnt += 1
                    elif r.get("damage_taken") is not None:
                        legacy_dmgs.append(float(r["damage_taken"]))
                if clean_dmgs:
                    dmg_samples = clean_dmgs[:10]
                elif legacy_dmgs and confounded_cnt == 0:
                    dmg_samples = legacy_dmgs[:10]

            char_key = str(st.get("char_name") or "").strip().lower()
            class_key = str(st.get("class_name") or "").strip().lower()
            clog_rows = []
            combat_columns = {
                row["name"] for row in self.db.conn.execute("PRAGMA table_info(combat_logs)").fetchall()
            }
            if char_key and class_key and {"char_key", "class_key"}.issubset(combat_columns):
                clog_rows = self.db.conn.execute(
                    """
                    SELECT damage_taken, resource_used FROM combat_logs
                    WHERE LOWER(mob_name) = LOWER(?) AND result = 'victory'
                      AND char_key = ? AND class_key = ?
                    ORDER BY id DESC LIMIT 10
                    """,
                    (target_mob.strip(), char_key, class_key),
                ).fetchall()
            if clog_rows:
                res_samples = [float(r["resource_used"] or 0) for r in clog_rows]
                if not has_encounter_dmgs and not dmg_samples:
                    dmg_samples = [float(r["damage_taken"] or 0) for r in clog_rows]
        if not has_encounter_dmgs and not dmg_samples and not res_samples:
            area = st.get("room_area")
            char_key = str(st.get("char_name") or "").strip().lower()
            class_key = str(st.get("class_name") or "").strip().lower()
            if area and char_key and class_key:
                encounter_columns = {
                    row["name"] for row in self.db.conn.execute("PRAGMA table_info(mob_encounters)").fetchall()
                }
                if {"char_key", "class_key"}.issubset(encounter_columns):
                    area_enc = self.db.conn.execute(
                        """
                        SELECT * FROM mob_encounters
                        WHERE LOWER(area) = LOWER(?) AND LOWER(outcome) = 'victory'
                          AND char_key = ? AND class_key = ?
                        ORDER BY utc_epoch DESC, id DESC LIMIT 25
                        """,
                        (area, char_key, class_key),
                    ).fetchall()
                else:
                    area_enc = []
            else:
                area_enc = []
                if area_enc:
                    has_encounter_dmgs = True
                    clean_dmgs = []
                    legacy_dmgs = []
                    confounded_cnt = 0
                    for row_a in area_enc:
                        r = dict(row_a)
                        mc = r.get("measurement_confidence")
                        if mc is not None and str(mc).strip() != "":
                            mc_str = str(mc).strip().lower()
                            if mc_str in ("clean", "partial") and r.get("clean_damage_taken") is not None:
                                clean_dmgs.append(float(r["clean_damage_taken"]))
                            elif mc_str in ("confounded", "unmeasured"):
                                confounded_cnt += 1
                        elif r.get("damage_taken") is not None:
                            legacy_dmgs.append(float(r["damage_taken"]))
                    if clean_dmgs:
                        dmg_samples = clean_dmgs[:15]
                    elif legacy_dmgs and confounded_cnt == 0:
                        dmg_samples = legacy_dmgs[:15]

                clog_rows = []
                combat_columns = {
                    row["name"] for row in self.db.conn.execute("PRAGMA table_info(combat_logs)").fetchall()
                }
                if char_key and class_key and {"char_key", "class_key"}.issubset(combat_columns):
                    clog_rows = self.db.conn.execute(
                        """
                        SELECT damage_taken, resource_used FROM combat_logs
                        WHERE LOWER(area) = LOWER(?) AND result = 'victory'
                          AND char_key = ? AND class_key = ?
                        ORDER BY id DESC LIMIT 15
                        """,
                        (area, char_key, class_key),
                    ).fetchall()
                if clog_rows:
                    res_samples = [float(r["resource_used"] or 0) for r in clog_rows]
                    if not has_encounter_dmgs and not dmg_samples:
                        dmg_samples = [float(r["damage_taken"] or 0) for r in clog_rows]

        ad = self.db.get_merged_adaptive_params(
            mob_name=target_mob,
            area=st.get("room_area"),
            class_name=st.get("class_name"),
        )
        rest_hp_mult = max(1.0, float(ad.get("rest_hp_mult") or 1.4))

        if dmg_samples:
            avg_dmg = sum(dmg_samples) / len(dmg_samples)
            max_dmg = max(dmg_samples)
            avg_res = (sum(res_samples) / len(res_samples)) if res_samples else 0.0
            hp_need = int(max(avg_dmg * rest_hp_mult, max_dmg * 1.15, hp_max_i * 0.40))
            res_need = int(max(avg_res * 1.25, res_max_i * 0.25)) if res_max_i > 0 else 0
        else:
            hp_need = int(hp_max_i * 0.55)
            avg_res = (sum(res_samples) / len(res_samples)) if res_samples else 0.0
            res_need = (
                int(max(avg_res * 1.25, res_max_i * 0.25))
                if (res_samples and res_max_i > 0)
                else (int(res_max_i * 0.35) if res_max_i > 0 else 0)
            )

        # Incorporate corroborated empirical encounter burst guidance upward only
        if self.knowledge is not None and target_mob:
            try:
                g = self.knowledge.get_effective_guidance(
                    target_mob,
                    domain="combat_encounter",
                    class_name=st.get("class_name"),
                    level=st.get("level"),
                )
                best_cl = g.get("best_claim")
                if best_cl and best_cl.get("source_type") == "empirical":
                    mbp = (best_cl.get("effects") or {}).get("max_burst_pct")
                    if mbp is not None and float(mbp) > 0:
                        hp_need = max(hp_need, int(hp_max_i * min(0.95, float(mbp) * 1.25)))
            except Exception:
                pass
        if self.world_intel is not None and target_mob and hasattr(self.world_intel, "get_verified_discovery_fact"):
            try:
                df = self.world_intel.get_verified_discovery_fact("mob", target_mob, "max_burst_pct")
                if df and df.get("provenance") != "player_supplied":
                    mbp = float(json.loads(df.get("fact_value_json") or "0"))
                    if mbp > 0:
                        hp_need = max(hp_need, int(hp_max_i * min(0.95, mbp * 1.25)))
            except Exception:
                pass

        # Clamp strictly below/up to max; for bp users keep safety buffer + margin
        target_hp = min(hp_max_i, max(1, hp_need))
        if self.uses_blood_points():
            target_res = min(res_max_i, max(res_need, self.bp_safety_buffer + 10)) if res_max_i > 0 else 0
        elif res_type in ("m", "mana", "psi"):
            target_res = min(res_max_i, res_need) if res_max_i > 0 else 0
        else:
            target_res = 0

        low_hp = hp_cur_i < hp_max_i and hp_cur_i < target_hp
        low_res = res_max_i > 0 and res_cur_i < res_max_i and res_cur_i < target_res
        needs_rest = bool(low_hp or low_res)
        reason = "ready"
        if low_hp and low_res:
            reason = f"hp({hp_cur_i}/{target_hp})_and_res({res_cur_i}/{target_res})"
        elif low_hp:
            reason = f"hp({hp_cur_i}<{target_hp})"
        elif low_res:
            reason = f"res({res_cur_i}<{target_res})"

        return {
            "needs_rest": needs_rest,
            "target_hp": target_hp,
            "target_res": target_res,
            "hp_cur": hp_cur_i,
            "hp_max": hp_max_i,
            "res_cur": res_cur_i,
            "res_max": res_max_i,
            "reason": reason,
        }

    def get_buff_refresh_lead_sec(
        self,
        buff_name: Optional[str] = None,
        *,
        scope: str = "global",
    ) -> dict[str, Any]:
        """Compute buff refresh lead seconds from adaptive params + verified empirical durations
        (strictly ignoring untested help claims and player_supplied observations)."""
        row = self.db.get_adaptive_params(scope)
        extra = (row.get("extra") if row else None) or {}
        margin = max(10.0, min(90.0, float(extra.get("buff_refresh_margin_sec", 25.0))))
        verified_dur: Optional[float] = None
        source = "adaptive_default"
        if (
            buff_name
            and self.world_intel is not None
            and hasattr(self.world_intel, "get_verified_discovery_fact")
        ):
            fact = self.world_intel.get_verified_discovery_fact("spell", buff_name, "duration_sec")
            if (
                fact
                and fact.get("status") in ("validated", "context-dependent")
                and fact.get("provenance") != "player_supplied"
            ):
                val = fact.get("mean_val")
                if val is None:
                    try:
                        val = json.loads(fact.get("fact_value_json") or "null")
                    except Exception:
                        val = None
                if val is not None and float(val) > 0:
                    verified_dur = float(val)
                    source = f"discovery_fact:{fact['status']}"
                    if verified_dur < margin * 2.0:
                        margin = max(5.0, round(verified_dur * 0.25, 2))
        return {
            "buff_name": buff_name,
            "lead_sec": round(margin, 2),
            "verified_duration_sec": verified_dur,
            "source": source,
        }

    async def cast_best_out_of_combat_heal(
        self,
        target_hp: Optional[int] = None,
        *,
        max_casts: int = 3,
    ) -> dict[str, Any]:
        """Cast strongest unlocked heal spell out of combat for non-bp classes via CommandGate."""
        if self.uses_blood_points():
            return {"healed": False, "casts": 0, "commands": [], "reason": "uses_blood_points"}

        st = self.db.get_character_state()
        if st.get("in_combat"):
            return {"healed": False, "casts": 0, "commands": [], "reason": "in_combat"}

        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        if hp_cur is None or not hp_max or int(hp_max) <= 0:
            return {"healed": False, "casts": 0, "commands": [], "reason": "vitals_unknown"}

        hp_before = int(hp_cur)
        hp_max_i = int(hp_max)
        goal_hp = min(hp_max_i, int(target_hp)) if target_hp is not None else hp_max_i
        if hp_before >= goal_hp:
            return {"healed": False, "casts": 0, "commands": [], "reason": "already_at_target"}

        cls = st.get("class_name")
        if not cls:
            return {"healed": False, "casts": 0, "commands": [], "reason": "class_unknown"}

        ooc_spells: tuple[tuple[str, int], ...] = (
            ("restoration", 50),
            ("heal", 35),
            ("cure critical", 20),
            ("cure serious", 15),
            ("cure light", 10),
        )
        parser = StreamParser()
        commands: list[str] = []
        failed_spells: set[str] = set()
        casts = 0
        stood_once = False
        cur_pos = str(st.get("position") or "").strip().lower()
        if cur_pos in ("resting", "sitting", "sleeping"):
            try:
                if cur_pos == "sleeping":
                    await self.gate.send("wake", cooldown_key="survival:ooc_wake", respect_cooldown=False)
                await self.gate.send("stand", cooldown_key="survival:ooc_stand", respect_cooldown=False)
                self.db.update_character_vitals(position="standing")
                commands.append("stand")
                stood_once = True
            except FailedActionError:
                pass

        for _ in range(max(1, int(max_casts))):
            cur_st = self.db.get_character_state()
            if cur_st.get("in_combat"):
                break
            cur_hp = int(cur_st.get("hp_cur") or 0)
            if cur_hp >= goal_hp:
                break

            cur_lvl = int(cur_st.get("level") or 1)
            res_cur = cur_st.get("resource_cur")
            chosen: Optional[tuple[str, int]] = None
            for sp_name, est_cost in ooc_spells:
                if sp_name in failed_spells:
                    continue
                if not self.db.character_has_usable_skill(
                    cls, sp_name, cur_lvl, char_name=cur_st.get("char_name")
                ):
                    continue
                if res_cur is not None and int(res_cur) < est_cost:
                    continue
                if self.gate.is_on_cooldown(f"survival:ooc_heal:{sp_name}"):
                    continue
                chosen = (sp_name, est_cost)
                break

            if chosen is None:
                break

            sp_name, _ = chosen
            cmd = f"cast '{sp_name}'"
            try:
                res = await self.gate.send(
                    cmd,
                    cooldown_key=f"survival:ooc_heal:{sp_name}",
                    respect_cooldown=False,
                )
            except FailedActionError:
                failed_spells.add(sp_name)
                break

            def _parse_cast_prompts(lines_in: list[str]) -> str:
                for raw_l in lines_in or []:
                    clean_l = strip_ansi(raw_l).strip()
                    pevt = parser.try_parse_prompt(clean_l, raw_l)
                    if pevt is not None:
                        d = pevt.data
                        upd: dict[str, Any] = {"hp_cur": d["hp_cur"], "in_combat": 1 if d["in_combat"] else 0}
                        if "hp_max" in d:
                            upd["hp_max"] = d["hp_max"]
                        if "resource_cur" in d:
                            upd["resource_cur"] = d["resource_cur"]
                        if "resource_max" in d:
                            upd["resource_max"] = d["resource_max"]
                        self.db.update_character_vitals(**upd)
                return "\n".join(strip_ansi(l) for l in (lines_in or [])).lower()

            joined_low = _parse_cast_prompts(res.lines)

            if any(
                ptok in joined_low
                for ptok in (
                    "too relaxed",
                    "must be standing",
                    "better stand up",
                    "while resting",
                    "while sitting",
                    "while sleeping",
                )
            ):
                if not stood_once:
                    stood_once = True
                    try:
                        if "sleeping" in joined_low:
                            await self.gate.send("wake", cooldown_key="survival:ooc_wake_retry", respect_cooldown=False)
                            commands.append("wake")
                        await self.gate.send("stand", cooldown_key="survival:ooc_stand_retry", respect_cooldown=False)
                        self.db.update_character_vitals(position="standing")
                        commands.append("stand")
                        res = await self.gate.send(
                            cmd,
                            cooldown_key=f"survival:ooc_heal:{sp_name}",
                            respect_cooldown=False,
                        )
                        joined_low = _parse_cast_prompts(res.lines)
                    except FailedActionError:
                        failed_spells.add(sp_name)
                        continue
                else:
                    self.db.update_character_vitals(position="resting")
                    failed_spells.add(sp_name)
                    continue

            refusal_tokens = (
                "don't have enough mana",
                "not enough mana",
                "you don't know",
                "haven't learned",
                "you can't",
                "you cannot",
                "lost your concentration",
                "too relaxed",
                "must be standing",
                "better stand up",
            )
            if res.outcome != "ok" or any(tok in joined_low for tok in refusal_tokens):
                failed_spells.add(sp_name)
                continue

            casts += 1
            commands.append(cmd)
            if self.run_analyzer is not None and hasattr(self.run_analyzer, "record_heal_cast"):
                self.run_analyzer.record_heal_cast()

        hp_after = int(self.db.get_character_state().get("hp_cur") or hp_before)
        return {
            "healed": casts > 0,
            "casts": casts,
            "commands": commands,
            "hp_before": hp_before,
            "hp_after": hp_after,
            "reason": "healed" if casts > 0 else "no_heal_cast",
        }

    async def cure_poison(
        self,
        *,
        in_combat: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Attempt out-of-combat poison cure via practised `cure poison` spell or verified safe consumable."""
        st = self.db.get_character_state()
        combat_flag = bool(st.get("in_combat")) if in_combat is None else bool(in_combat)
        if combat_flag:
            return {"cured": False, "reason": "in_combat"}

        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        char_name = st.get("char_name")
        res_cur = st.get("resource_cur")

        if (
            self.db.character_has_usable_skill(cls, "cure poison", lvl, char_name=char_name)
            and (res_cur is None or int(res_cur) >= 15)
            and not self.gate.is_on_cooldown("survival:cure_poison")
        ):
            cmd = "cast 'cure poison'"
            try:
                res = await self.gate.send(cmd, cooldown_key="survival:cure_poison")
                joined = "\n".join(strip_ansi(l) for l in (res.lines or [])).lower()
                if res.outcome == "ok" and not any(
                    tok in joined
                    for tok in ("don't know", "haven't learned", "not enough mana", "lost your concentration")
                ):
                    self.clear_sleep_fever_block()
                    return {"cured": True, "method": "spell", "command": cmd, "lines": res.lines}
            except FailedActionError:
                pass

        if self.supplies is not None and hasattr(self.supplies, "use_consumable"):
            sup_res = await self.supplies.use_consumable("cure_poison", in_combat=False)
            if sup_res.get("used"):
                self.clear_sleep_fever_block()
                return {
                    "cured": True,
                    "method": "consumable",
                    "command": sup_res.get("command"),
                    "item_key": sup_res.get("item_key"),
                }

        return {"cured": False, "reason": "no_viable_cure_poison"}

    async def rest_for_next_fight(
        self,
        target_mob: Optional[str] = None,
        *,
        mapper: Optional[Any] = None,
        crawler: Optional[Any] = None,
        max_crawler_items: int = 3,
    ) -> dict[str, Any]:
        """Rest only until HP/resource meet next-fight threshold; travel to regen room and crawl help while resting."""
        if self.is_stun_hold_active():
            return {
                "rested": False,
                "needs_rest": True,
                "stun_blocked": True,
                "reason": "stun_hold_active",
            }
        self.learn_regen_rooms_from_help()
        st_check = self.db.get_character_state()
        if st_check.get("hp_max") is None or int(st_check.get("hp_max") or 0) <= 0:
            return {
                "rested": False,
                "needs_rest": False,
                "needs_prompt_max_hp": True,
                "reason": "hp_max_unknown",
            }
        plan = self.compute_rest_threshold(target_mob=target_mob)
        if not plan["needs_rest"]:
            return {"rested": False, "reason": "ready_for_next_fight", **plan}

        evac = await self._evacuate_wet_room_for_rest(mapper=mapper)
        if evac.get("was_wet") and not evac.get("moved"):
            return {
                "rested": False,
                "needs_rest": True,
                "wet_blocked": True,
                "reason": "wet_room_unsafe_to_rest",
                **plan,
            }

        ooc_res = await self.cast_best_out_of_combat_heal(target_hp=plan["target_hp"])
        if ooc_res.get("healed"):
            plan = self.compute_rest_threshold(target_mob=target_mob)
            if not plan["needs_rest"]:
                return {
                    "rested": False,
                    "ooc_healed": True,
                    "ooc_heal": ooc_res,
                    "commands": list(ooc_res.get("commands") or []),
                    "ready_for_next_fight": True,
                    "reason": "ooc_heal_satisfied",
                    **plan,
                }

        st = self.db.get_character_state()
        start_ts = self._clock()
        moved_to_regen: Optional[str] = None
        best_regen = self.find_best_regen_room(
            st.get("room_key"),
            resource_type=(st.get("resource_type") or "mana"),
        )
        if best_regen and best_regen.get("steps", 0) > 0 and mapper is not None:
            for direction, next_key in best_regen["path"]:
                ok_m, _ = await mapper.step_move(direction, expected_to_key=next_key)
                if not ok_m:
                    break
                moved_to_regen = next_key

        commands_sent: list[str] = []
        if not self.gate.is_on_cooldown("survival:rest"):
            try:
                rres = await self.gate.send("rest", cooldown_key="survival:rest")
                if rres.outcome == "ok" and self._wake_or_stand_confirmed(rres.lines):
                    commands_sent.append("rest")
                    self.db.update_character_vitals(position="resting")
            except FailedActionError:
                pass

        # Advance background help crawl ONLY if >=10 kills, full HP, and not in combat
        crawl_res = None
        if crawler is not None and hasattr(crawler, "crawl_remaining_step"):
            try:
                st_crawl = self.db.get_character_state()
                hp_c = st_crawl.get("hp_cur")
                hp_m = st_crawl.get("hp_max")
                kill_cnt = self.db.count_character_class_kills(player_state=st_crawl)
                if (
                    kill_cnt >= 10
                    and not st_crawl.get("in_combat")
                    and hp_c is not None
                    and hp_m is not None
                    and int(hp_m) > 0
                    and int(hp_c) >= int(hp_m)
                    and crawler.has_pending_background_crawl()
                ):
                    crawl_res = await crawler.crawl_remaining_step(max_items=max_crawler_items)
            except Exception:
                crawl_res = None

        # Check updated vitals after rest / crawl ticks
        after = self.compute_rest_threshold(target_mob=target_mob)
        hp_gain = max(0, after["hp_cur"] - plan["hp_cur"])
        res_gain = max(0, after["res_cur"] - plan["res_cur"])
        elapsed = max(0.1, self._clock() - start_ts)

        cur_after_state = self.db.get_character_state()
        if hp_gain > 0 or res_gain > 0:
            self.record_regen_tick(
                cur_after_state.get("room_key"),
                hp_gain=hp_gain,
                resource_gain=res_gain,
                elapsed_sec=elapsed,
                resource_type=(cur_after_state.get("resource_type") or "mana"),
                area=cur_after_state.get("room_area"),
                room_title=cur_after_state.get("room_title"),
            )

        if not after["needs_rest"] and commands_sent:
            try:
                sres = await self.gate.send("stand", cooldown_key="survival:stand")
                if sres.outcome == "ok" and self._wake_or_stand_confirmed(sres.lines):
                    commands_sent.append("stand")
                    self.db.update_character_vitals(position="standing")
            except FailedActionError:
                pass

        self.db.record_perf_metric(
            "rest",
            elapsed,
            area=cur_after_state.get("room_area"),
            target=target_mob,
            command="rest",
            detail={
                "target_hp": plan["target_hp"],
                "target_res": plan["target_res"],
                "regen_room": moved_to_regen or (best_regen["room_key"] if best_regen else None),
                "ready_after": not after["needs_rest"],
            },
        )
        return {
            "rested": True,
            "commands": commands_sent,
            "regen_room": moved_to_regen or (best_regen["room_key"] if best_regen else None),
            "ready_for_next_fight": not after["needs_rest"],
            "crawl_progress": crawl_res,
            **after,
        }

