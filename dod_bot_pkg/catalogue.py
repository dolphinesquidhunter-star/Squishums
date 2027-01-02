"""Item, Mob, Drop, and Shop Catalogue for Dawn of Demise (Python 3.10+ stdlib only).

Part B:
- Tracks mobs sighted, spawns, aggro, consider results, alignment, XP baselines, and kill_history.
- Links kills to loot from `You get X from the corpse of Y.` and `the corpse of Y holds: ...`
  while strictly separating coin/money loot from item drops (coins are NEVER stored as items).
- Identifies items via `cast 'identify' <item>`, keeps full raw text, logs any unrecognized
  lines to `unknown_lines`, flags the item, enforces Vampire/Demon `bp` safety buffer,
  and falls back to `examine` / `value` / `compare` when identify is unavailable.
- Parses shop `list` output into `shops` + `shop_items`.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase, clean_mob_presence_name
from dod_bot_pkg.parser import (
    StreamParser,
    parse_mob_equipment_lines,
    strip_ansi,
    strip_item_flags,
)
from dod_bot_pkg.survival import SurvivalPlanner

# Identify output patterns
ID_OBJECT_RE = re.compile(r"^Object\s+'([^']+)'\s+is\s+(?:a|an|type\s+)?([A-Za-z0-9 _-]+)\.?$", re.IGNORECASE)
ID_SPECIAL_RE = re.compile(r"^Special properties:\s*(.+?)\.?$", re.IGNORECASE)
ID_WEIGHT_VAL_LVL_RE = re.compile(
    r"^Its weight is\s+(\d+),\s*value is\s+(\d+),\s*and level is\s+(\d+)\.?$",
    re.IGNORECASE,
)
ID_CAPACITY_RE = re.compile(
    r"^.+?\s+appears to be of (?:a|an)\s+(.+?)\s+capacity\.?$",
    re.IGNORECASE,
)
ID_AFFECTS_RE = re.compile(r"^Affects\s+(.+?)\s+by\s+(-?\d+|.+?)\.?$", re.IGNORECASE)
ID_AC_RE = re.compile(r"^Armor\s+class\s+is\s+(-?\d+)(?:\s+of\s+(-?\d+))?\.?$", re.IGNORECASE)
ID_DAMAGE_RE = re.compile(r"^Damage\s+is\s+(\d+)\s+to\s+(\d+)(?:\s*\(average\s+(\d+)\))?\.?$", re.IGNORECASE)
ID_SPELLS_LINE_RE = re.compile(r"^Level\s+(\d+)\s+spells?\s+of:?\s*(.+?)\.?$", re.IGNORECASE)
ID_WEAR_LINE_RE = re.compile(r"^(?:Can be worn on|Wear locations?):\s*(.+?)\.?$", re.IGNORECASE)
ID_LABEL_VALUE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 _/-]{1,32}):\s*(.+)$")

# Coin patterns that must NEVER be treated as items
COIN_ITEM_RE = re.compile(
    r"^(?:a pile of\s+)?(?:\d+|some|a few|many)?\s*(?:gold|silver|copper|platinum|mithril)\s*(?:coins?|pieces?)?$",
    re.IGNORECASE,
)

# Shop list patterns (SMAUG variations + DoD cp/sp/ep/gp/pp shorthands)
_SHOP_CURR_RE = r"gold|silver|copper|platinum|electrum|mithril|gp|sp|cp|pp|ep"
_CURRENCY_ALIAS = {
    "cp": "copper",
    "sp": "silver",
    "ep": "electrum",
    "gp": "gold",
    "pp": "platinum",
}


def _norm_shop_currency(tok: Optional[str], default: str = "gold") -> str:
    if not tok:
        return default
    low = tok.strip().lower()
    return _CURRENCY_ALIAS.get(low, low)


SHOP_BRACKET_RE = re.compile(
    rf"^\[\s*(\d+)\s+([\d,]+)(?:\s*({_SHOP_CURR_RE}))?\s*\]\s*(?:\(\s*([^)]+)\s*\)\s*)?(.+)$",
    re.IGNORECASE,
)
# SMAUG variants also include a stock/quantity marker (often "---") as the
# third bracket field, e.g. "[10 100 ---] a healing potion".
SHOP_BRACKET_STOCK_RE = re.compile(
    r"^\[\s*(\d+)\s+([\d,]+)\s+([^\]\s]+)\s*\]\s*(.+)$",
    re.IGNORECASE,
)
SHOP_NUM_RE = re.compile(
    rf"^\s*(\d+)\)\s*(?:\[\s*(?:Lv|Lvl|Level)?\s*(\d+)\s*\]\s*)?([\d,]+)\s*({_SHOP_CURR_RE})?\s*[-:]?\s*(.+)$",
    re.IGNORECASE,
)
SHOP_PRICE_WORD_RE = re.compile(
    rf"^\s*(?:\[\s*(\d+)\s*\]\s*)?([\d,]+)\s+({_SHOP_CURR_RE})\s+(?:coins?\s+)?[-:]?\s*(.+)$",
    re.IGNORECASE,
)


def is_coin_text(text: str) -> bool:
    s = strip_ansi(text).strip().rstrip(".")
    if not s:
        return False
    if COIN_ITEM_RE.match(s):
        return True
    if re.search(r"\b(?:gold|silver|copper|platinum|mithril)\s+(?:coins?|pieces?)\b", s, re.IGNORECASE):
        return True
    return False


NON_AGGRO_KNOWN_MOBS: tuple[str, ...] = ("gorstal", "yigos")


def is_non_aggro_known_mob(name: str) -> bool:
    low = strip_ansi(name).strip().lower()
    return any(m in low for m in NON_AGGRO_KNOWN_MOBS)


@dataclass
class ParsedIdentify:
    name: str
    item_type: Optional[str] = None
    wear_location: Optional[str] = None
    special_properties: Optional[str] = None
    weight: Optional[int] = None
    value: Optional[int] = None
    level: Optional[int] = None
    capacity: Optional[str] = None
    spells_line: Optional[str] = None
    stats: list[tuple[str, str]] = field(default_factory=list)
    unknown_lines: list[str] = field(default_factory=list)
    raw_text: str = ""


def parse_identify_output(
    lines: list[str], fallback_name: str = "unknown item"
) -> ParsedIdentify:
    plain_lines = [strip_ansi(l).strip() for l in lines if strip_ansi(l).strip()]
    res = ParsedIdentify(name=fallback_name, raw_text="\n".join(plain_lines))

    for line in plain_lines:
        m = ID_OBJECT_RE.match(line)
        if m:
            res.name = m.group(1).strip()
            res.item_type = m.group(2).strip().lower()
            continue

        m = ID_SPECIAL_RE.match(line)
        if m:
            res.special_properties = m.group(1).strip()
            continue

        m = ID_WEIGHT_VAL_LVL_RE.match(line)
        if m:
            res.weight = int(m.group(1))
            res.value = int(m.group(2))
            res.level = int(m.group(3))
            continue

        m = ID_CAPACITY_RE.match(line)
        if m:
            res.capacity = m.group(1).strip().lower()
            res.stats.append(("capacity", res.capacity))
            continue

        m = ID_SPELLS_LINE_RE.match(line)
        if m:
            res.spells_line = line
            res.stats.append(("Spells", line))
            continue

        m = ID_WEAR_LINE_RE.match(line)
        if m:
            res.wear_location = m.group(1).strip().lower()
            res.stats.append(("Wear locations", res.wear_location))
            continue

        m = ID_AFFECTS_RE.match(line)
        if m:
            stat_name = m.group(1).strip()
            stat_val = m.group(2).strip()
            res.stats.append((f"Affects {stat_name}", stat_val))
            continue

        m = ID_AC_RE.match(line)
        if m:
            res.stats.append(("Armor class", m.group(1)))
            continue

        m = ID_DAMAGE_RE.match(line)
        if m:
            avg = m.group(3)
            if avg:
                res.stats.append(("Damage average", avg))
            res.stats.append(("Damage", f"{m.group(1)}-{m.group(2)}"))
            continue

        m = ID_LABEL_VALUE_RE.match(line)
        if m:
            label = m.group(1).strip()
            val = m.group(2).strip()
            low_label = label.lower()
            if "wear" in low_label:
                res.wear_location = val
            res.stats.append((label, val))
            continue

        # Any other line is unrecognized -> log & flag item
        res.unknown_lines.append(line)

    return res


def parse_shop_list_output(lines: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    items: list[dict[str, Any]] = []
    unknown: list[str] = []
    for raw in lines:
        s = strip_ansi(raw).strip()
        if not s:
            continue
        low = s.lower()
        if (
            low.startswith("[lv")
            or low.startswith("[ lv")
            or low.startswith("item")
            or low.startswith("no ")
            or "offers you" in low
            or "you can buy" in low
            or set(s) <= set("-=_* []")
        ):
            continue

        m = SHOP_BRACKET_RE.match(s)
        if m:
            items.append(
                {
                    "level": int(m.group(1)),
                    "price": int(m.group(2).replace(",", "")),
                    "currency": _norm_shop_currency(m.group(3), "gold"),
                    "qty_text": m.group(4).strip() if m.group(4) else None,
                    "item_name": m.group(5).strip(),
                    "raw_line": s,
                }
            )
            continue

        m = SHOP_BRACKET_STOCK_RE.match(s)
        if m:
            items.append(
                {
                    "level": int(m.group(1)),
                    "price": int(m.group(2).replace(",", "")),
                    "currency": "gold",
                    "qty_text": m.group(3).strip(),
                    "item_name": m.group(4).strip(),
                    "raw_line": s,
                }
            )
            continue

        m = SHOP_NUM_RE.match(s)
        if m:
            items.append(
                {
                    "level": int(m.group(2)) if m.group(2) else None,
                    "price": int(m.group(3).replace(",", "")),
                    "currency": _norm_shop_currency(m.group(4), "gold"),
                    "qty_text": None,
                    "item_name": m.group(5).strip(),
                    "raw_line": s,
                }
            )
            continue

        m = SHOP_PRICE_WORD_RE.match(s)
        if m:
            items.append(
                {
                    "level": int(m.group(1)) if m.group(1) else None,
                    "price": int(m.group(2).replace(",", "")),
                    "currency": _norm_shop_currency(m.group(3), "gold"),
                    "qty_text": None,
                    "item_name": m.group(4).strip(),
                    "raw_line": s,
                }
            )
            continue

        from dod_bot_pkg.parser import DOD_SHOP_LINE_RE, parse_fare_copper

        m_dod = DOD_SHOP_LINE_RE.match(s)
        if m_dod:
            price_cp = parse_fare_copper(m_dod.group(3))
            if price_cp > 0:
                items.append(
                    {
                        "level": int(m_dod.group(1)),
                        "price": price_cp,
                        "currency": "copper",
                        "qty_text": None,
                        "item_name": m_dod.group(2).strip(),
                        "raw_line": s,
                    }
                )
                continue

        unknown.append(s)
    return items, unknown


class CatalogueManager:
    """Manages mob sightings, kills/XP/damage, drops (no coins), item identify, and shops."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        survival: SurvivalPlanner,
        clock: Optional[Callable[[], float]] = None,
        identify_bp_cost: int = 2,
        config: Optional[BotConfig] = None,
        supplies: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.survival = survival
        self._clock = clock or time.monotonic
        self.identify_bp_cost = identify_bp_cost
        self.config = config or BotConfig()
        self.supplies = supplies
        self.knowledge = knowledge
        self.world_intel = world_intel

        # Active combat tracking per target
        self._active_target: Optional[str] = None
        self._combat_start_ts: Optional[float] = None
        self._damage_taken_in_fight: int = 0
        self._bot_initiated: bool = False
        self._pending_kill: Optional[dict[str, Any]] = None
        self.integration: Optional[Any] = None
        self._seed_hobgoblin_keep_sources()

    def reset_transient_state(self) -> None:
        """Clear active fight / pending kill tracking across character session switches."""
        self._active_target = None
        self._combat_start_ts = None
        self._damage_taken_in_fight = 0
        self._bot_initiated = False
        self._pending_kill = None

    def _seed_hobgoblin_keep_sources(self) -> None:
        seeds = (
            ("mob_drop", "orc thief", "Hobgoblin Keep", "1607-1609", "an orc's ring", "Magical"),
            ("mob_drop", "Gorstal", "Hobgoblin Keep", "1707", "a black key", None),
            ("mob_drop", "Gorstal", "Hobgoblin Keep", "1707", "a hobgoblin's ring", "Magical"),
            ("mob_drop", "Gorstal", "Hobgoblin Keep", "1707", "an iron helmet", "Magical"),
            ("mob_drop", "Gorstal", "Hobgoblin Keep", "1707", "a thorn whip", "Magical"),
            ("mob_drop", "Gorstal", "Hobgoblin Keep", "1707", "an iron buckler", None),
        )
        for stype, sname, area, rrange, iname, flags in seeds:
            self.db.seed_gear_source(
                source_type=stype,
                source_name=sname,
                area=area,
                room_range=rrange,
                item_name=iname,
                flags=flags,
            )

    @staticmethod
    def _derive_keyword(name: str) -> str:
        clean, _ = strip_item_flags(name)
        words = [w.strip(".,!?:;'\"") for w in clean.lower().split() if w.strip(".,!?:;'\"")]
        skip = {"a", "an", "the", "of", "some", "pair", "piece", "slice"}
        meaningful = [w for w in words if w not in skip]
        return meaningful[-1] if meaningful else (words[-1] if words else clean.lower())

    def log_item_encounter(
        self,
        item_name: str,
        *,
        source: str,
        keywords: Optional[str] = None,
        item_type: Optional[str] = None,
        wear_location: Optional[str] = None,
        special_properties: Optional[str] = None,
        weight: Optional[int] = None,
        value: Optional[int] = None,
        level: Optional[int] = None,
        capacity: Optional[str] = None,
        spells_line: Optional[str] = None,
        raw_identify_text: Optional[str] = None,
        stats: Optional[list[tuple[str, str]]] = None,
        origin_mob: Optional[str] = None,
        origin_room_key: Optional[str] = None,
        enqueue_identify: bool = True,
    ) -> Optional[str]:
        clean_name, flags = strip_item_flags(item_name)
        if not clean_name or is_coin_text(clean_name):
            return None
        from dod_bot_pkg.parser import is_non_mob_entity

        if is_non_mob_entity(clean_name):
            return None

        st = self.db.get_character_state()
        kw = (keywords or self._derive_keyword(clean_name)).strip()
        if kw.lower() in {"", "here", "there", "ground", "floor", "wall", "none"}:
            return None
        props = special_properties
        if flags:
            flag_str = " ".join(f.lower() for f in flags)
            props = f"{props} {flag_str}".strip() if props else flag_str

        low_all = f"{clean_name} {props or ''} {raw_identify_text or ''}".lower()
        review_flag = False
        review_reason: Optional[str] = None
        if any(w in low_all for w in ("cursed", "nodrop", "no-drop", "noremove", "no-remove")):
            review_flag = True
            review_reason = "cursed_or_noremove_flag"
        elif any(w in low_all for w in ("locked", "sealed", "no-equip")):
            review_flag = True
            review_reason = "locked_item_flag"

        item_key = self.db.upsert_item(
            name=clean_name,
            keywords=kw,
            item_type=item_type,
            wear_location=wear_location,
            special_properties=props,
            weight=weight,
            value=value,
            level=level,
            capacity=capacity,
            spells_line=spells_line,
            raw_identify_text=raw_identify_text,
            stats=stats,
            source=source,
            increment_seen=True,
            origin_mob=origin_mob,
            origin_room_key=origin_room_key,
            seen_char_class=st.get("class_name"),
            seen_char_level=st.get("level"),
            needs_review=True if review_flag else None,
            review_reason=review_reason,
        )

        if "key" in clean_name.lower().split() or (item_type and item_type.lower() == "key"):
            self.db.add_keep_item(clean_name, item_key=item_key, reason="key", keyword=kw)

        is_identified = bool(item_type and (stats or wear_location or raw_identify_text))
        if enqueue_identify and not is_identified:
            self.db.enqueue_identify_item(item_key, clean_name, kw, source=source)

        self.db.set_kv("loadout_reeval_needed", True)
        return item_key

    # ------------------------------------------------------------------
    # Mob sightings, aggro, consider, and kill_history
    # ------------------------------------------------------------------
    def record_mob_sighting(
        self,
        mob_name: str,
        room_key: str,
        room_vnum: Optional[int],
        area: str,
        aggro: Optional[bool] = None,
        *,
        source: str = "room_look",
        state: str = "confirmed_present",
    ) -> None:
        clean = clean_mob_presence_name(mob_name) or mob_name.strip()
        if not clean:
            return
        eff_aggro = False if is_non_aggro_known_mob(clean) else aggro
        self.db.upsert_mob(name=clean, aggro=eff_aggro)
        self.db.record_mob_spawn(
            clean, room_key, room_vnum, area, source=source, state=state
        )

    def lookup_mob_level_from_help_or_db(self, mob_name: str) -> Optional[int]:
        clean = mob_name.strip()
        row = self.db.conn.execute(
            "SELECT mob_level FROM mobs WHERE LOWER(name) = LOWER(?)",
            (clean,),
        ).fetchone()
        if row and row["mob_level"] is not None:
            return int(row["mob_level"])

        # Search help topics (e.g. `help start`: "Ankheg: 17, Adventurer's: 2")
        for topic in self.db.get_all_help_topics_with_body():
            body = topic.get("body_plain") or ""
            if not body:
                continue
            m = re.search(
                rf"\b{re.escape(clean)}\b\s*:\s*(\d+)",
                body,
                re.IGNORECASE,
            )
            if m:
                return int(m.group(1))
        return None

    def detect_entry_aggro(
        self,
        attacker: str,
        room_key: Optional[str],
        *,
        entry_round_open: bool,
        bot_initiated: bool = False,
    ) -> Optional[dict[str, Any]]:
        if not entry_round_open or bot_initiated or not room_key:
            return None
        clean = attacker.strip()
        if not clean or is_non_aggro_known_mob(clean):
            return None
        lvl = self.lookup_mob_level_from_help_or_db(clean)
        self.db.upsert_mob(name=clean, aggro=True, mob_level=lvl)
        self.db.flag_room_aggro_on_entry(room_key, clean, mob_level=lvl)
        return {"room_key": room_key, "mob_name": clean, "mob_level": lvl}

    async def inspect_mob_consider(self, mob_keyword: str, mob_name: str) -> Optional[str]:
        if self.gate.is_on_cooldown(f"catalogue:consider:{mob_keyword.lower()}"):
            return None
        try:
            res = await self.gate.send(
                f"consider {mob_keyword}",
                cooldown_key=f"catalogue:consider:{mob_keyword.lower()}",
            )
        except FailedActionError:
            return None
        if res.outcome != "ok":
            return None
        joined = "\n".join(strip_ansi(l) for l in res.lines).strip()
        align: Optional[str] = None
        low = joined.lower()
        for word in ("satanic", "demonic", "evil", "wicked", "neutral", "good", "angelic", "saintly"):
            if re.search(rf"\b{word}\b", low):
                align = word
                break
        m_lvl = re.search(r"\b(?:level|lvl|lv)\s*[:.]?\s*(\d+)\b", low)
        mob_lvl = int(m_lvl.group(1)) if m_lvl else self.lookup_mob_level_from_help_or_db(mob_name)
        self.db.upsert_mob(name=mob_name, consider_text=joined, mob_alignment=align, mob_level=mob_lvl)
        return joined

    def start_combat_tracking(self, mob_name: str, bot_initiated: bool = True) -> None:
        self._active_target = mob_name.strip()
        self._combat_start_ts = self._clock()
        self._damage_taken_in_fight = 0
        self._bot_initiated = bot_initiated

    def record_hp_damage_tick(self, hp_lost: int) -> None:
        if hp_lost > 0 and self._active_target:
            self._damage_taken_in_fight += hp_lost

    def flush_pending_kill(self) -> None:
        if not self._pending_kill:
            return
        pk = self._pending_kill
        self.db.record_kill(
            mob_name=pk["mob_name"],
            room_key=pk["room_key"],
            room_vnum=pk["room_vnum"],
            area=pk["area"],
            xp_gained=pk["xp_gained"],
            time_to_kill_sec=pk["time_to_kill_sec"],
            damage_taken=pk["damage_taken"],
            mob_alignment=pk["mob_alignment"],
        )
        self._pending_kill = None

    def process_game_lines(
        self,
        lines: list[str],
        *,
        room_key: Optional[str] = None,
        room_vnum: Optional[int] = None,
        area: Optional[str] = None,
        flush_pending_kill: bool = True,
    ) -> dict[str, int]:
        """Replay or live-process combat/loot/sighting lines cleanly."""
        parser = StreamParser()
        st = self.db.get_character_state()
        r_key = room_key or st.get("room_key") or "unknown::unknown::unknown"
        r_vnum = room_vnum if room_vnum is not None else st.get("room_vnum")
        r_area = area or st.get("room_area") or "Unknown Area"

        stats = {"kills": 0, "drops": 0, "coins": 0, "spawns": 0, "body_parts": 0}
        prev_hp = st.get("hp_cur")

        def _handle_events(evts: list[Any]) -> None:
            nonlocal prev_hp
            for evt in evts:
                if evt.kind in ("prompt_standard", "prompt_combat"):
                    new_hp = evt.data.get("hp_cur")
                    if prev_hp is not None and new_hp is not None and int(new_hp) < int(prev_hp):
                        self.record_hp_damage_tick(int(prev_hp) - int(new_hp))
                    prev_hp = new_hp
                    continue

                if evt.kind == "combat_outgoing":
                    target = evt.data.get("target")
                    if target and self._active_target != target:
                        self.start_combat_tracking(target, bot_initiated=True)
                    continue

                if evt.kind == "mob_presence":
                    mob_name = clean_mob_presence_name(evt.data.get("mob", "")) or evt.data.get("mob", "").strip()
                    if mob_name:
                        self.record_mob_sighting(mob_name, r_key, r_vnum, r_area, aggro=False)
                        self.db.record_mob_respawn_observed(
                            mob_name, r_key, clock_ts=self._clock(), area=r_area
                        )
                        stats["spawns"] += 1
                    continue

                if evt.kind == "combat_incoming":
                    attacker = clean_mob_presence_name(evt.data.get("attacker")) or evt.data.get("attacker")
                    if attacker:
                        if not self._active_target:
                            # Mob struck first without bot initiating -> aggro (unless non-aggro override)!
                            is_aggro = not is_non_aggro_known_mob(attacker)
                            self.start_combat_tracking(attacker, bot_initiated=False)
                            self.record_mob_sighting(attacker, r_key, r_vnum, r_area, aggro=is_aggro)
                            stats["spawns"] += 1
                    continue

                if evt.kind == "combat_kill":
                    self.flush_pending_kill()
                    mob_name = clean_mob_presence_name(evt.data["target"]) or evt.data["target"].strip()
                    self.record_mob_sighting(mob_name, r_key, r_vnum, r_area)
                    self.db.record_mob_kill_ts(
                        mob_name, r_key, clock_ts=self._clock(), area=r_area
                    )
                    stats["spawns"] += 1
                    ttk: Optional[float] = None
                    if self._combat_start_ts is not None:
                        ttk = max(0.0, self._clock() - self._combat_start_ts)
                    mob_row = self.db.conn.execute(
                        "SELECT mob_alignment FROM mobs WHERE LOWER(name) = LOWER(?)", (mob_name,)
                    ).fetchone()
                    self._pending_kill = {
                        "mob_name": mob_name,
                        "room_key": r_key,
                        "room_vnum": r_vnum,
                        "area": r_area,
                        "xp_gained": 0,
                        "time_to_kill_sec": ttk,
                        "damage_taken": self._damage_taken_in_fight,
                        "mob_alignment": mob_row["mob_alignment"] if mob_row else None,
                    }
                    self._active_target = None
                    self._combat_start_ts = None
                    self._damage_taken_in_fight = 0
                    stats["kills"] += 1
                    continue

                if evt.kind == "combat_xp":
                    xp = int(evt.data["xp"])
                    if self._pending_kill is not None:
                        self._pending_kill["xp_gained"] = xp
                        self.flush_pending_kill()
                    continue

                if evt.kind == "body_part":
                    mob_nm = evt.data.get("mob_name", "").strip()
                    part_nm = evt.data.get("body_part", "").strip().lower()
                    if mob_nm and part_nm:
                        self.db.record_cooking_source(
                            mob_nm, part_nm, area=r_area, room_key=r_key
                        )
                        stats["body_parts"] += 1
                    continue

                if evt.kind == "combat_loot_coin":
                    # Money ONLY — NEVER store as an item!
                    stats["coins"] += 1
                    continue

                if evt.kind == "combat_loot_item":
                    raw_item = evt.data["item_name"].strip()
                    corpse_of = evt.data["corpse_of"].strip()
                    clean_item, flags = strip_item_flags(raw_item)
                    if is_coin_text(clean_item):
                        stats["coins"] += 1
                        continue
                    self.db.record_mob_drop(corpse_of, clean_item)
                    self.db.verify_gear_source(corpse_of, clean_item, room_key=r_key)
                    self.log_item_encounter(
                        raw_item,
                        source="corpse",
                        special_properties=" ".join(f.lower() for f in flags) if flags else None,
                        origin_mob=corpse_of,
                        origin_room_key=r_key,
                    )
                    stats["drops"] += 1
                    continue

                if evt.kind == "combat_corpse_contents":
                    corpse_of = evt.data["corpse_of"].strip()
                    raw_items = evt.data.get("items")
                    if raw_items is None:
                        raw_items = [p.strip() for p in evt.data["contents"].split(",") if p.strip()]
                    for part in raw_items:
                        clean_part, flags = strip_item_flags(part)
                        if not clean_part or clean_part.lower().rstrip(".") == "nothing":
                            continue
                        if is_coin_text(clean_part):
                            stats["coins"] += 1
                            continue
                        self.db.record_mob_drop(corpse_of, clean_part)
                        self.db.verify_gear_source(corpse_of, clean_part, room_key=r_key)
                        self.log_item_encounter(
                            part,
                            source="corpse",
                            special_properties=" ".join(f.lower() for f in flags) if flags else None,
                            origin_mob=corpse_of,
                            origin_room_key=r_key,
                        )
                        stats["drops"] += 1
                    continue

        for raw in lines:
            _handle_events(parser.feed_line(raw))
        _handle_events(parser.flush_pending())
        if flush_pending_kill:
            self.flush_pending_kill()
        return stats

    # ------------------------------------------------------------------
    # Item identification (`cast 'identify'`, bp guard, fallbacks)
    # ------------------------------------------------------------------
    def _has_verified_identify_book_available(self) -> bool:
        if self.supplies is not None and hasattr(self.supplies, "has_verified_identify_book"):
            if self.supplies.has_verified_identify_book() is not None:
                return True
        for r in self.db.get_all_consumables(include_empty=False, role="identify"):
            if (
                not bool(r.get("needs_verification"))
                and bool(r.get("identified"))
                and str(r.get("use_verb") or "").strip().lower() in ("read", "recite")
                and int(r.get("count") or 0) > 0
            ):
                return True
        return False

    def is_identify_capable(self) -> bool:
        st = self.db.get_character_state()
        cls = st.get("class_name")
        eff_lvl = int(st.get("level") or 1)
        if self.db.character_has_usable_skill(
            cls, "identify", eff_lvl, char_name=st.get("char_name")
        ):
            return True
        if self._has_verified_identify_book_available():
            return True
        if bool(self.db.get_kv("book_of_the_lands_verified")):
            return True
        return False

    def _has_identify_skill(self) -> bool:
        st = self.db.get_character_state()
        cls = st.get("class_name")
        eff_lvl = int(st.get("level") or 1)
        return self.db.character_has_usable_skill(
            cls, "identify", eff_lvl, char_name=st.get("char_name")
        )

    def _record_identified_output(
        self,
        lines: list[str],
        *,
        kw: str,
        hint: str,
        method: str,
    ) -> dict[str, Any]:
        st_now = self.db.get_character_state()
        parsed = parse_identify_output(lines, fallback_name=hint)
        for unk in parsed.unknown_lines:
            self.db.log_unknown_line(
                raw_ansi=unk,
                plain_text=unk,
                context_mode="catalogue_identify",
                room_vnum=st_now.get("room_vnum"),
            )
        item_key = self.db.upsert_item(
            name=parsed.name,
            keywords=kw,
            item_type=parsed.item_type,
            wear_location=parsed.wear_location,
            special_properties=parsed.special_properties,
            weight=parsed.weight,
            value=parsed.value,
            level=parsed.level,
            capacity=parsed.capacity,
            spells_line=parsed.spells_line,
            raw_identify_text=parsed.raw_text,
            unrecognized_lines_flagged=bool(parsed.unknown_lines),
            stats=parsed.stats,
            seen_char_class=st_now.get("class_name"),
            seen_char_level=st_now.get("level"),
        )
        if "key" in parsed.name.lower().split() or (parsed.item_type and parsed.item_type.lower() == "key"):
            self.db.add_keep_item(parsed.name, item_key=item_key, reason="key", keyword=kw)
        if parsed.item_type and any(t in parsed.item_type for t in ("potion", "scroll")):
            from dod_bot_pkg.bosses import BossEngine

            c_type = "potion" if "potion" in parsed.item_type else "scroll"
            role, effects = BossEngine.classify_consumable_effects(c_type, parsed.raw_text)
            self.db.upsert_consumable(
                item_key=item_key,
                item_name=parsed.name,
                keyword=kw.lower(),
                item_type=c_type,
                role=role,
                effects=effects,
                count_delta=1,
                identified=True,
                raw_text=parsed.raw_text,
            )
        self.db.mark_identify_queue_done(item_key, status="done")
        self.db.set_kv("loadout_reeval_needed", True)
        return {
            "method": method,
            "item_key": item_key,
            "flagged": bool(parsed.unknown_lines),
            "unknown_count": len(parsed.unknown_lines),
        }

    async def identify_or_inspect_item(
        self,
        item_keyword: str,
        *,
        item_name_hint: Optional[str] = None,
        max_cast_attempts: int = 2,
    ) -> dict[str, Any]:
        """Identify item via unlocked spell, verified identify book, or examine/value/compare."""
        kw = item_keyword.strip()
        hint = item_name_hint or kw

        st_now = self.db.get_character_state()
        cls = st_now.get("class_name")
        eff_lvl = int(st_now.get("level") or 1)
        can_cast_identify = self.db.character_has_usable_skill(
            cls, "identify", eff_lvl, char_name=st_now.get("char_name")
        )
        bp_ok, bp_reason = self.survival.can_spend_bp(self.identify_bp_cost)
        res_type_now = str(st_now.get("resource_type") or "").lower()
        res_cur_now = st_now.get("resource_cur")
        low_mana_with_book = (
            res_type_now in ("m", "mana", "psi")
            and res_cur_now is not None
            and int(res_cur_now) < 15
            and self._has_verified_identify_book_available()
        )

        if (
            can_cast_identify
            and bp_ok
            and not low_mana_with_book
            and not self.gate.is_on_cooldown(f"catalogue:id:{kw.lower()}")
        ):
            for _attempt in range(max_cast_attempts):
                # Re-check Vampire/Demon bp buffer before EVERY cast / retry
                bp_ok_now, _ = self.survival.can_spend_bp(self.identify_bp_cost)
                if not bp_ok_now:
                    break
                try:
                    res = await self.gate.send(
                        f"cast 'identify' {kw}",
                        cooldown_key=f"catalogue:id:{kw.lower()}",
                    )
                except FailedActionError:
                    break

                joined_low = "\n".join(strip_ansi(l) for l in res.lines).lower()
                if "lost your concentration" in joined_low:
                    continue

                if res.outcome == "ok" and res.lines:
                    return self._record_identified_output(
                        res.lines, kw=kw, hint=hint, method="identify"
                    )

        # Try verified identify book (e.g. Nestor's Book of Lands) if spell not unlocked or unavailable
        if (
            self.supplies is not None
            and hasattr(self.supplies, "has_verified_identify_book")
            and self.supplies.has_verified_identify_book() is not None
        ):
            book_res = await self.supplies.use_identify_book(kw)
            if book_res.get("used") and book_res.get("lines"):
                return self._record_identified_output(
                    book_res["lines"], kw=kw, hint=hint, method="identify_book"
                )

        # Fallback for non-identify classes OR when Vampire/Demon bp buffer prevents casting
        fallback_raw: list[str] = []
        fallback_cmds = (f"examine {kw}", f"value {kw}", f"compare {kw}")
        for cmd in fallback_cmds:
            cd_key = f"catalogue:fb:{cmd.lower()}"
            if self.gate.is_on_cooldown(cd_key):
                continue
            try:
                res = await self.gate.send(cmd, cooldown_key=cd_key)
                if res.outcome == "ok" and res.lines:
                    fallback_raw.extend(strip_ansi(l) for l in res.lines)
            except FailedActionError:
                continue

        reason = bp_reason if not bp_ok else ("no_identify_skill" if not can_cast_identify else "identify_failed")
        st_fb = self.db.get_character_state()
        item_key = self.db.upsert_item(
            name=hint,
            keywords=kw,
            raw_identify_text="\n".join(fallback_raw) if fallback_raw else None,
            unrecognized_lines_flagged=False,
            source=f"fallback:{reason}",
            seen_char_class=st_fb.get("class_name"),
            seen_char_level=st_fb.get("level"),
        )
        self.db.enqueue_identify_item(item_key, hint, kw, source=f"fallback:{reason}")
        return {
            "method": "fallback_inspect",
            "reason": reason,
            "item_key": item_key,
            "flagged": False,
        }

    # ------------------------------------------------------------------
    # Mob Equipment Inspection (`look <mob>`) & Shops (`list`)
    # ------------------------------------------------------------------
    async def inspect_mob_equipment(
        self,
        mob_keyword: str,
        mob_name: str,
        *,
        room_key: Optional[str] = None,
        source: str = "mob_equipment",
    ) -> list[dict[str, Any]]:
        st = self.db.get_character_state()
        r_key = room_key or st.get("room_key")
        cd_key = f"catalogue:look_mob:{mob_keyword.lower()}"
        if self.gate.is_on_cooldown(cd_key):
            return []
        try:
            res = await self.gate.send(f"look {mob_keyword}", cooldown_key=cd_key)
        except FailedActionError:
            return []
        if res.outcome != "ok":
            return []

        self.db.upsert_mob(name=mob_name, equipment_inspected=True)
        slots = parse_mob_equipment_lines(res.lines)
        logged: list[dict[str, Any]] = []
        for entry in slots:
            item_key = self.log_item_encounter(
                entry["raw_item"],
                source=source,
                wear_location=entry["slot_desc"],
                special_properties=" ".join(f.lower() for f in entry["flags"]) if entry["flags"] else None,
                origin_mob=mob_name,
                origin_room_key=r_key,
                enqueue_identify=True,
            )
            logged.append({**entry, "item_key": item_key})
        return logged

    async def catalogue_current_room_shop(
        self, player_state: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Cartobot-style opportunistic shop discovery when a room contains people or mobs."""
        st = player_state or self.db.get_character_state()
        room_key = str(st.get("room_key") or "")
        if not room_key:
            return {"attempted": False, "reason": "no_current_room"}

        room = self.db.get_room(room_key)
        if not room:
            return {"attempted": False, "reason": "room_not_catalogued"}
        try:
            presence = json.loads(room.get("mobs_seen_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            presence = []
        if not isinstance(presence, list) or not presence:
            return {"attempted": False, "reason": "room_has_no_presence"}

        scan_state = self.db.get_kv("catalogue_shop_scan_state")
        if not isinstance(scan_state, dict):
            scan_state = {}
        previous = scan_state.get(room_key) or {}
        now = time.time()
        was_shop = bool(previous.get("is_shop"))
        if not previous:
            known_shop = self.db.conn.execute(
                "SELECT 1 FROM shops WHERE room_key = ? LIMIT 1", (room_key,)
            ).fetchone()
            was_shop = bool(known_shop)
        try:
            last_attempt = float(previous.get("last_attempt") or 0.0)
        except (TypeError, ValueError):
            last_attempt = 0.0
        retryable_failure = bool(previous.get("retryable"))
        if previous and not was_shop:
            if not retryable_failure:
                return {"attempted": False, "reason": "room_already_checked_not_shop"}
            if now - last_attempt < 60.0:
                return {"attempted": False, "reason": "shop_scan_retry_backoff"}
        if was_shop and now - last_attempt < 600.0:
            return {"attempted": False, "reason": "known_shop_recently_checked"}

        shopkeeper = next(
            (
                clean_mob_presence_name(str(line))
                for line in presence
                if clean_mob_presence_name(str(line))
            ),
            None,
        ) or str(room.get("title") or f"merchant in room {room.get('vnum') or room_key}")

        try:
            result = await self.catalogue_shop(shopkeeper, room_key=room_key)
        except FailedActionError:
            # A gate refusal/cooldown is not evidence that this room is not a shop.
            scan_state[room_key] = {
                "last_attempt": now, "is_shop": was_shop, "retryable": True
            }
            self.db.set_kv("catalogue_shop_scan_state", scan_state)
            return {"attempted": False, "reason": "shop_list_action_blocked", "shopkeeper": shopkeeper}

        if result.get("outcome") not in (None, "ok"):
            scan_state[room_key] = {
                "last_attempt": now, "is_shop": was_shop, "retryable": True
            }
            self.db.set_kv("catalogue_shop_scan_state", scan_state)
            return {
                "attempted": False,
                "reason": f"shop_list_{result.get('outcome')}",
                "shopkeeper": shopkeeper,
                **result,
            }

        # Once a room is known to be a shop, an empty/temporarily sold-out
        # list must not demote it to an ordinary room. Unknown list lines also
        # remain retryable rather than being mistaken for proof of no shop.
        count = int(result.get("count") or 0)
        is_shop = was_shop or count > 0
        retryable = bool(not is_shop and int(result.get("unknown_count") or 0) > 0)
        scan_state[room_key] = {
            "last_attempt": now, "is_shop": is_shop, "retryable": retryable
        }
        self.db.set_kv("catalogue_shop_scan_state", scan_state)
        return {"attempted": True, "shopkeeper": shopkeeper, **result}

    async def catalogue_shop(
        self, shopkeeper: str, room_key: Optional[str] = None
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        r_key = room_key or st.get("room_key")
        r_vnum = st.get("room_vnum")
        area = st.get("room_area")

        res = await self.gate.send("list", cooldown_key=f"catalogue:shop:{r_key}:{shopkeeper}")
        if res.outcome != "ok":
            return {"shop_key": None, "count": 0, "outcome": res.outcome}

        raw_text = "\n".join(strip_ansi(l) for l in res.lines)
        parsed_items, unknown = parse_shop_list_output(res.lines)
        for u in unknown:
            self.db.log_unknown_line(u, u, "catalogue_shop_list", room_vnum=r_vnum)
        # Like Cartobot, a room is a shop only when list returns actual stock.
        # Do not persist every ordinary NPC room as an empty merchant.
        if not parsed_items:
            return {"shop_key": None, "count": 0, "unknown_count": len(unknown), "outcome": "ok"}

        shop_key = self.db.upsert_shop(
            shopkeeper=shopkeeper,
            room_key=r_key,
            room_vnum=r_vnum,
            area=area,
            raw_list_text=raw_text,
        )
        charisma_now = st.get("charisma")
        for it in parsed_items:
            self.db.upsert_shop_item(
                shop_key=shop_key,
                item_name=it["item_name"],
                price=it["price"],
                currency=it["currency"],
                level=it["level"],
                qty_text=it["qty_text"],
                raw_line=it["raw_line"],
                charisma_seen=charisma_now,
            )
            self.log_item_encounter(
                it["item_name"],
                source=f"shop:{shopkeeper}",
                level=it["level"],
                value=it["price"],
                origin_room_key=r_key,
                enqueue_identify=True,
            )

        # A fully parsed list response is a snapshot of current stock, not an
        # append-only history. Retire rows absent from that snapshot (including
        # old prices for the same item). If any line was unrecognized, retain the
        # previous rows: deleting on a partial parse could erase valid knowledge.
        if not unknown:
            current_stock = {
                (str(it["item_name"]).strip().casefold(), int(it["price"]))
                for it in parsed_items
            }
            stale_rows = self.db.conn.execute(
                "SELECT id, item_name, price FROM shop_items WHERE shop_key = ?",
                (shop_key,),
            ).fetchall()
            stale_ids = [
                int(row["id"])
                for row in stale_rows
                if (str(row["item_name"]).strip().casefold(), int(row["price"]))
                not in current_stock
            ]
            if stale_ids:
                self.db.conn.executemany(
                    "DELETE FROM shop_items WHERE id = ?",
                    [(row_id,) for row_id in stale_ids],
                )
                self.db.conn.commit()

        return {
            "shop_key": shop_key,
            "count": len(parsed_items),
            "outcome": "ok",
            "unknown_count": len(unknown),
            "charisma_seen": charisma_now,
            "items": parsed_items,
        }

    # ------------------------------------------------------------------
    # 10-Level Bracket Coverage, "learning" -> "planning" Phase & Report
    # ------------------------------------------------------------------
    @staticmethod
    def level_to_bracket(level: int) -> str:
        lvl = max(1, int(level))
        lo = ((lvl - 1) // 10) * 10 + 1
        hi = lo + 9
        return f"{lo}-{hi}"

    @staticmethod
    def _bracket_bounds(bracket: str) -> tuple[int, int]:
        m = re.match(r"^\s*(\d+)\s*-\s*(\d+)\s*$", bracket)
        if m:
            return int(m.group(1)), int(m.group(2))
        return 1, 10

    def _area_matches_bracket(self, area_row: dict[str, Any], lo: int, hi: int) -> bool:
        rmin = area_row.get("rec_min_level")
        rmax = area_row.get("rec_max_level")
        if rmin is not None or rmax is not None:
            a_lo = int(rmin if rmin is not None else rmax)
            a_hi = int(rmax if rmax is not None else rmin)
            return a_lo <= hi and a_hi >= lo
        lr = str(area_row.get("level_range") or "")
        m = re.search(r"(\d+)\s*(?:-|to)\s*(\d+)", lr, re.IGNORECASE)
        if m:
            a_lo, a_hi = int(m.group(1)), int(m.group(2))
            return a_lo <= hi and a_hi >= lo
        avg = area_row.get("avg_mob_level")
        if avg is not None:
            return lo <= int(avg) <= hi
        return False

    def set_bracket_phase_gating(self, enabled: bool = True) -> None:
        self.db.set_kv("catalogue_phase_gating_enabled", bool(enabled))

    def refresh_catalogue_coverage(
        self,
        bracket: Optional[str] = None,
        *,
        enable_phase_gating: bool = True,
    ) -> dict[str, Any]:
        if enable_phase_gating:
            self.db.set_kv("catalogue_phase_gating_enabled", True)

        st = self.db.get_character_state()
        cur_lvl = int(st.get("level") or 1)
        eff_bracket = bracket or self.level_to_bracket(cur_lvl)
        lo, hi = self._bracket_bounds(eff_bracket)

        all_areas = [
            dict(r)
            for r in self.db.conn.execute("SELECT * FROM areas").fetchall()
        ]
        bracket_areas = {
            r["name"] for r in all_areas if self._area_matches_bracket(r, lo, hi)
        }

        # Fallback: include areas seen in rooms/mobs/kills for this character bracket when areas table is sparse
        if not bracket_areas:
            for r in self.db.conn.execute(
                "SELECT DISTINCT area FROM rooms WHERE area IS NOT NULL"
            ).fetchall():
                bracket_areas.add(str(r["area"]))
            for r in self.db.conn.execute(
                "SELECT DISTINCT area FROM mob_spawns WHERE area IS NOT NULL"
            ).fetchall():
                bracket_areas.add(str(r["area"]))

        area_map: dict[str, dict[str, int]] = {
            a: {
                "mobs_known": 0,
                "mobs_with_drops_logged": 0,
                "mobs_3plus_kills": 0,
                "kills_logged": 0,
                "items_known": 0,
                "shops_known": 0,
                "shops_listed": 0,
            }
            for a in bracket_areas
        }

        kill_target = int(getattr(self.config, "catalogue_mob_kill_target", 3))
        min_items_known = int(getattr(self.config, "catalogue_min_items_known", 40))
        mob_cov_pct_req = float(getattr(self.config, "catalogue_mob_coverage_pct", 0.80))

        # Collect mobs in bracket (by mob_level OR by mob_spawns area)
        mob_rows = [
            dict(r)
            for r in self.db.conn.execute(
                """
                SELECT m.name, m.mob_level, ms.area
                FROM mobs m
                LEFT JOIN mob_spawns ms ON LOWER(m.name) = LOWER(ms.mob_name)
                """
            ).fetchall()
        ]
        drop_mobs = {
            str(r["mob_name"]).lower()
            for r in self.db.conn.execute("SELECT DISTINCT mob_name FROM mob_drops").fetchall()
        }
        kills_by_mob: dict[str, int] = {}
        kills_by_area: dict[str, int] = {}
        for r in self.db.conn.execute(
            "SELECT mob_name, area, COUNT(*) AS c FROM kill_history GROUP BY mob_name, area"
        ).fetchall():
            m_low = str(r["mob_name"]).lower()
            c = int(r["c"] or 0)
            kills_by_mob[m_low] = kills_by_mob.get(m_low, 0) + c
            if r["area"]:
                a_name = str(r["area"])
                kills_by_area[a_name] = kills_by_area.get(a_name, 0) + c

        seen_mobs_in_bracket: dict[str, bool] = {}
        for mr in mob_rows:
            m_name = str(mr["name"])
            m_low = m_name.lower()
            m_lvl = mr["mob_level"]
            m_area = mr["area"] or "Unknown Area"
            in_bracket = False
            if m_lvl is not None:
                in_bracket = lo <= int(m_lvl) <= hi
            elif m_area in bracket_areas:
                in_bracket = True
            if not in_bracket:
                continue

            seen_mobs_in_bracket[m_low] = True
            bucket = area_map.setdefault(
                m_area,
                {
                    "mobs_known": 0,
                    "mobs_with_drops_logged": 0,
                    "mobs_3plus_kills": 0,
                    "kills_logged": 0,
                    "items_known": 0,
                    "shops_known": 0,
                    "shops_listed": 0,
                },
            )
            bucket["mobs_known"] += 1
            if m_low in drop_mobs:
                bucket["mobs_with_drops_logged"] += 1
            if kills_by_mob.get(m_low, 0) >= kill_target:
                bucket["mobs_3plus_kills"] += 1

        for a_name, bucket in area_map.items():
            bucket["kills_logged"] = kills_by_area.get(a_name, 0)

        # Items known in bracket
        item_rows = [
            dict(r)
            for r in self.db.conn.execute(
                """
                SELECT i.item_key, i.level, i.seen_char_level, i.origin_room_key, r.area AS room_area
                FROM items i
                LEFT JOIN rooms r ON i.origin_room_key = r.room_key
                """
            ).fetchall()
        ]
        items_known_total = 0
        for ir in item_rows:
            lvl = ir.get("level")
            seen_lvl = ir.get("seen_char_level")
            r_area = ir.get("room_area")
            in_b = False
            if lvl is not None:
                in_b = lo <= int(lvl) <= hi
            elif seen_lvl is not None:
                in_b = lo <= int(seen_lvl) <= hi
            else:
                in_b = (r_area in area_map) or (eff_bracket == self.level_to_bracket(cur_lvl))
            if in_b:
                items_known_total += 1
                if r_area and r_area in area_map:
                    area_map[r_area]["items_known"] += 1

        # Shops in towns / bracket
        shop_rows = [
            dict(r)
            for r in self.db.conn.execute("SELECT * FROM shops").fetchall()
        ]
        shops_known_total = len(shop_rows)
        shops_listed_total = 0
        for sr in shop_rows:
            is_listed = bool(str(sr.get("raw_list_text") or "").strip())
            if is_listed:
                shops_listed_total += 1
            s_area = sr.get("area") or "Unknown Area"
            if s_area in area_map:
                area_map[s_area]["shops_known"] += 1
                if is_listed:
                    area_map[s_area]["shops_listed"] += 1

        mobs_known_total = len(seen_mobs_in_bracket)
        mobs_3plus_total = sum(
            1 for m_low in seen_mobs_in_bracket if kills_by_mob.get(m_low, 0) >= kill_target
        )
        mob_cov_pct = (mobs_3plus_total / mobs_known_total) if mobs_known_total > 0 else 0.0
        all_shops_listed = (shops_listed_total >= shops_known_total)
        id_capable = self.is_identify_capable()

        if id_capable and all_shops_listed and (
            items_known_total >= min_items_known
            or (mobs_known_total > 0 and mob_cov_pct >= mob_cov_pct_req)
        ):
            phase = "planning"
        else:
            phase = "learning"

        for a_name, bucket in area_map.items():
            self.db.upsert_catalogue_coverage(
                bracket=eff_bracket,
                area=a_name,
                mobs_known=bucket["mobs_known"],
                mobs_with_drops_logged=bucket["mobs_with_drops_logged"],
                mobs_3plus_kills=bucket["mobs_3plus_kills"],
                kills_logged=bucket["kills_logged"],
                items_known=bucket["items_known"],
                shops_known=bucket["shops_known"],
                shops_listed=bucket["shops_listed"],
                phase=phase,
            )

        self.db.set_kv(f"catalogue_phase::{eff_bracket}", phase)
        return {
            "bracket": eff_bracket,
            "phase": phase,
            "identify_capable": id_capable,
            "items_known": items_known_total,
            "mobs_known": mobs_known_total,
            "mobs_3plus_kills": mobs_3plus_total,
            "mob_coverage_pct": round(mob_cov_pct, 3),
            "shops_known": shops_known_total,
            "shops_listed": shops_listed_total,
            "all_shops_listed": all_shops_listed,
            "areas": [
                {"area": a, **b} for a, b in sorted(area_map.items(), key=lambda kv: (kv[1]["kills_logged"], kv[0]))
            ],
        }

    def get_bracket_phase(self, level: Optional[int] = None) -> str:
        st = self.db.get_character_state()
        lvl = int(level if level is not None else (st.get("level") or 1))
        bracket = self.level_to_bracket(lvl)
        summary = self.refresh_catalogue_coverage(bracket=bracket, enable_phase_gating=True)
        return str(summary["phase"])

    def get_lowest_coverage_areas(
        self,
        level: Optional[int] = None,
        *,
        exclude_danger: bool = True,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        if int(limit) <= 0:
            return []
        st = self.db.get_character_state()
        lvl = int(level if level is not None else (st.get("level") or 1))
        bracket = self.level_to_bracket(lvl)
        summary = self.refresh_catalogue_coverage(bracket=bracket, enable_phase_gating=False)

        danger_areas: set[str] = set()
        if exclude_danger:
            for r in self.db.conn.execute(
                "SELECT DISTINCT area FROM rooms WHERE dangerous = 1 OR aggro_on_entry = 1"
            ).fetchall():
                if r["area"]:
                    danger_areas.add(str(r["area"]).lower())
            boss_rooms = self.db.get_kv("boss_danger_rooms", {}) or {}
            for rk in boss_rooms:
                rm = self.db.get_room(rk)
                if rm and rm.get("area"):
                    danger_areas.add(str(rm["area"]).lower())

        no_combat_kv = self.db.get_kv("no_combat_rooms") or {}
        no_combat_keys = {str(k) for k, v in no_combat_kv.items() if v} if isinstance(no_combat_kv, dict) else set()
        out: list[dict[str, Any]] = []
        current_room_key = str(st.get("room_key") or "").strip()
        current_area = str(st.get("room_area") or "").strip().lower()
        ordered_areas = sorted(
            summary["areas"],
            key=lambda r: (
                int(r.get("kills_logged") or 0),
                int(r.get("mobs_with_drops_logged") or 0),
                int(r.get("items_known") or 0),
                str(r.get("area") or ""),
            ),
        )
        for row in ordered_areas:
            a_name = str(row["area"])
            # Coverage gaps are not permission to send a low-level character
            # into an area above its documented level range. Use the area's
            # recommended minimum and any verified area-ladder minimum.
            area_meta = self.db.get_area(a_name) or {}
            min_levels: list[int] = []
            try:
                if area_meta.get("rec_min_level") is not None:
                    min_levels.append(int(area_meta["rec_min_level"]))
            except (TypeError, ValueError):
                pass
            if hasattr(self.db, "get_area_ladder"):
                ladder_rows = self.db.get_area_ladder(a_name)
                for ladder_row in ladder_rows:
                    if bool(ladder_row.get("verified")) and ladder_row.get("min_level") is not None:
                        try:
                            min_levels.append(int(ladder_row["min_level"]))
                        except (TypeError, ValueError):
                            pass
            min_level = max(min_levels) if min_levels else None
            if min_level is not None and min_level > lvl + 2:
                continue
            unreachable_key = f"planner:unreachable_zone:{a_name.strip().lower()}"
            if self.gate is not None and self.gate.is_on_cooldown(unreachable_key):
                continue
            if exclude_danger and (a_name.lower() in danger_areas or "ankheg" in a_name.lower()):
                continue
            if current_room_key:
                # Do not "sweep" the room we are already standing in. The
                # verified-exit exploration phase owns local frontiers.
                if current_area and a_name.strip().lower() == current_area:
                    continue
                # A coverage gap is actionable only if the target area is
                # reachable in the unified map. Cartobot edges are advisory:
                # the orchestrator re-verifies each individual step live.
                from dod_bot_pkg.mapper import find_shortest_path

                live_rows = self.db.conn.execute(
                    """
                    SELECT room_key, vnum FROM rooms
                    WHERE LOWER(area) = LOWER(?)
                      AND dangerous = 0
                      AND aggro_on_entry = 0
                    ORDER BY vnum ASC
                    """,
                    (a_name,),
                ).fetchall()
                live_by_vnum = {
                    int(r["vnum"]): str(r["room_key"])
                    for r in live_rows
                    if r["vnum"] is not None
                }
                target_keys = [str(r["room_key"]) for r in live_rows]
                if hasattr(self.db, "list_cartobot_rooms"):
                    for cr in self.db.list_cartobot_rooms(area=a_name):
                        vnum = int(cr["vnum"])
                        target_key = live_by_vnum.get(vnum) or (
                            f"{vnum}::{cr['name']}::{cr['area']}"
                        )
                        if target_key not in target_keys:
                            target_keys.append(target_key)
                route = None
                for target_key in target_keys[:10]:
                    route = find_shortest_path(
                        self.db,
                        current_room_key,
                        target_key,
                        avoid_dangerous=True,
                        char_level=lvl,
                        allow_cartobot=True,
                        include_unverified=True,
                    )
                    if route is not None:
                        break
                if route is None:
                    continue
            else:
                route = None
            # Also skip areas with rooms flagged dangerous ONLY (if all known rooms in area are dangerous)
            if exclude_danger:
                non_danger_rows = self.db.conn.execute(
                    "SELECT room_key FROM rooms WHERE LOWER(area) = LOWER(?) AND dangerous = 0 AND aggro_on_entry = 0",
                    (a_name,),
                ).fetchall()
                total_r = self.db.conn.execute(
                    "SELECT COUNT(*) AS c FROM rooms WHERE LOWER(area) = LOWER(?)",
                    (a_name,),
                ).fetchone()
                if total_r and int(total_r["c"] or 0) > 0 and len(non_danger_rows) == 0:
                    continue
                if total_r and int(total_r["c"] or 0) > 0 and int(row.get("mobs_known") or 0) == 0:
                    if non_danger_rows and all(str(nr["room_key"]) in no_combat_keys for nr in non_danger_rows):
                        continue
            selected = dict(row)
            if current_room_key and route is not None:
                selected["path"] = list(route)
                selected["uses_cartobot"] = True
            out.append(selected)
            if len(out) >= max(0, int(limit)):
                break

        return out

    def write_catalogue_report(
        self, path: Optional[str | Path] = None
    ) -> Path:
        st = self.db.get_character_state()
        lvl = int(st.get("level") or 1)
        bracket = self.level_to_bracket(lvl)
        summary = self.refresh_catalogue_coverage(bracket=bracket, enable_phase_gating=False)
        cov_rows = self.db.get_catalogue_coverage()
        newest_items = [
            dict(r)
            for r in self.db.conn.execute(
                "SELECT name, item_type, wear_location, level, source, times_seen, first_seen FROM items ORDER BY first_seen DESC LIMIT 15"
            ).fetchall()
        ]
        id_queue = self.db.get_pending_identify_queue(limit=50)
        needs_rev = self.db.get_items_needing_review()
        sweep_next = self.get_lowest_coverage_areas(level=lvl, exclude_danger=True, limit=5)

        lines: list[str] = [
            f"Dawn of Demise Catalogue Coverage Report (Level {lvl}, Bracket {bracket})",
            f"Current Phase: {summary['phase']}",
            f"Identify Capable: {summary['identify_capable']} | Items Known: {summary['items_known']} | Mobs 3+ Kills: {summary['mobs_3plus_kills']}/{summary['mobs_known']} ({summary['mob_coverage_pct']*100:.1f}%) | Shops Listed: {summary['shops_listed']}/{summary['shops_known']}",
            "",
            "== Coverage Per Bracket & Area ==",
        ]
        if not cov_rows:
            lines.append("  (no coverage rows yet)")
        for r in cov_rows:
            lines.append(
                f"  [{r['bracket']}] {r['area']}: mobs={r['mobs_known']} drops_logged={r['mobs_with_drops_logged']} kills={r['kills_logged']} items={r['items_known']} shops={r['shops_listed']}/{r['shops_known']} phase={r['phase']}"
            )

        lines.extend(["", "== Newest Items =="])
        if not newest_items:
            lines.append("  (none)")
        for it in newest_items:
            lines.append(
                f"  {it['name']} (type={it.get('item_type') or '?'}, slot={it.get('wear_location') or '?'}, lvl={it.get('level') or '?'}, src={it.get('source') or '?'}, seen={it.get('times_seen', 1)})"
            )

        lines.extend(["", f"== Identify Queue ({len(id_queue)} pending) =="])
        for q in id_queue[:15]:
            lines.append(f"  {q['item_name']} (kw={q['keyword']}, src={q.get('source') or '?'})")

        lines.extend(["", f"== Items Needing Review ({len(needs_rev)}) =="])
        for nr in needs_rev[:15]:
            lines.append(f"  {nr['name']} ({nr.get('review_reason') or 'review'})")

        lines.extend(["", "== Next Areas To Sweep =="])
        if not sweep_next:
            lines.append("  (none)")
        for a in sweep_next:
            lines.append(
                f"  {a['area']} (kills={a['kills_logged']}, drops_logged={a['mobs_with_drops_logged']}, items={a['items_known']})"
            )

        out_path = Path(path or self.config.catalogue_report_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out_path
