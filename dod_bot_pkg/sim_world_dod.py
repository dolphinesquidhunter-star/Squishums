"""Evidence-backed persistent Dawn of Demise (tdod.org:4000) simulated server world.

Subclasses `SimulatedMudWorld` so all outbound commands strictly pass through
`CommandGate` on `BotBrain(simulation_isolated=True)` with zero live Telnet/Mudlet I/O.

Every room, mob, shop, quest, and game mechanic carries explicit provenance in:
- `observed`: Direct room/prompt/command transcript evidence (`kzi.txt`, `GPTR2.txt`,
  `GPT3.txt`, `GPTR.txt`, `2026-12-20#23-05-18.txt`)
- `help_documented`: In-game help files & Chronicles (`egg.txt`)
- `cartobot_observed`: Recorded vnums, bank/shop rules, hazards & navigation notes
  (`cartobot/dodbot.py` & `dod_bot_pkg/cartobot_importer.py`)
- `inferred_from_help_range`: Higher-level mainland zones (Lv10-100) whose area titles,
  themes, and level progression derive from Chronicles/ladder/quest help files where
  exact live vnum room logs were not yet captured in the repository.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.replay_sim import FakeClock, SimExit, SimItem, SimMob, SimRoom, SimulatedMudWorld

VALID_EVIDENCE_PROVENANCE: frozenset[str] = frozenset(
    {
        "observed",
        "help_documented",
        "cartobot_observed",
        "inferred_from_help_range",
        "unknown",
    }
)

_DIR_ABBREV: dict[str, str] = {
    "n": "north",
    "s": "south",
    "e": "east",
    "w": "west",
    "u": "up",
    "d": "down",
    "ne": "northeast",
    "nw": "northwest",
    "se": "southeast",
    "sw": "southwest",
}

COIN_VALUES_CP: dict[str, int] = {
    "copper": 1,
    "cp": 1,
    "silver": 10,
    "sp": 10,
    "electrum": 50,
    "ep": 50,
    "gold": 100,
    "gp": 100,
    "platinum": 500,
    "pp": 500,
}


def xp_for_next_level(level: int) -> int:
    """Deterministic DoD-scaled XP threshold per level (fast enough for offline verification)."""
    lvl = max(1, int(level))
    return 1000 * lvl + 250 * (lvl * lvl // 4)


@dataclass
class DoDRoomProvenance:
    vnum: int
    provenance: str
    source_ref: str
    is_bank: bool = False
    is_norecall: bool = False
    has_fountain: bool = False
    mana_regen_boost: bool = False
    requires_fly_up: bool = False


def _serialize_item(it: SimItem, *, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    d = {
        "name": it.name,
        "keyword": it.keyword,
        "item_type": it.item_type,
        "slot": it.slot,
        "level": int(it.level),
        "hitroll": int(it.hitroll),
        "damroll": int(it.damroll),
        "ac": int(it.ac),
        "hp_bonus": int(it.hp_bonus),
        "spell": it.spell,
        "identified": bool(it.identified),
        "price_copper": int(it.price_copper),
        "contents": list(it.contents),
    }
    if extra:
        d.update(extra)
    return d


def _deserialize_item(data: dict[str, Any]) -> SimItem:
    return SimItem(
        name=str(data["name"]),
        keyword=str(data["keyword"]),
        item_type=str(data.get("item_type", "misc")),
        slot=str(data.get("slot", "hold")),
        level=int(data.get("level", 1)),
        hitroll=int(data.get("hitroll", 0)),
        damroll=int(data.get("damroll", 0)),
        ac=int(data.get("ac", 0)),
        hp_bonus=int(data.get("hp_bonus", 0)),
        spell=str(data.get("spell", "")),
        identified=bool(data.get("identified", True)),
        price_copper=int(data.get("price_copper", 100)),
        contents=list(data.get("contents") or []),
    )


class DawnOfDemiseWorld(SimulatedMudWorld):
    """Persistent, evidence-backed Dawn of Demise simulation server."""

    def __init__(
        self,
        *,
        seed: Optional[int] = 4242,
        clock: Optional[FakeClock] = None,
        latency_range: tuple[float, float] = (0.01, 0.03),
        chaos_mode: bool = False,
        initial_char: Optional[dict[str, Any]] = None,
        xp_multiplier: float = 1.0,
        bleed_1716_title: bool = False,
        fast_light_ticks: Optional[int] = None,
    ) -> None:
        c = dict(initial_char or {})
        c.setdefault("name", c.get("char_name", "Loriska"))
        c.setdefault("race", "Drow")
        c.setdefault("class_name", "Cleric")
        c.setdefault("level", 1)
        c.setdefault("hp", 64)
        c.setdefault("hp_max", 64)
        c.setdefault("mana", 120)
        c.setdefault("mana_max", 120)
        c.setdefault("bp", 15)
        c.setdefault("bp_max", 15)
        c.setdefault("mv", 200)
        c.setdefault("mv_max", 200)
        c.setdefault("xp", 0)
        c.setdefault("xp_needed", xp_for_next_level(int(c.get("level", 1))))
        c.setdefault("alignment", -1000)
        c.setdefault("gold", 0)
        c.setdefault("silver", 0)
        c.setdefault("copper", 250)
        c.setdefault("practices", 3)
        c.setdefault("trains", 1)
        c.setdefault("room_vnum", 1730)
        c.setdefault("recall_menu_only", True)
        c.setdefault("inventory_max", 5)
        c.setdefault("dod_affect_none_msg", True)
        if "skills" not in c:
            cls_low = str(c.get("class_name", "Cleric")).strip().lower()
            lvl_i = int(c.get("level", 1))
            if cls_low in ("warrior", "thief", "assassin"):
                sk = {"slash": 25, "dodge": 10 if lvl_i >= 2 else 1}
            elif cls_low in ("vampire", "demon"):
                sk = {"slash": 25, "feed": 25, "dodge": 1}
                if (cls_low == "vampire" and lvl_i >= 15) or (cls_low == "demon" and lvl_i >= 12):
                    sk["identify"] = 75
            elif cls_low in ("mage", "cleric", "angel", "druid", "augurer", "paladin", "ranger"):
                sk = {"slash": 20, "cure light": 25, "armor": 20}
                id_lvl = 10 if cls_low in ("mage", "cleric", "angel") else (13 if cls_low == "druid" else (16 if cls_low in ("augurer", "paladin") else 24))
                if lvl_i >= id_lvl:
                    sk["identify"] = 75
            else:
                sk = {"slash": 25}
            c["skills"] = sk

        super().__init__(
            seed=seed,
            clock=clock,
            latency_range=latency_range,
            pager_chunk_size=24,
            chaos_mode=chaos_mode,
            initial_char=c,
        )
        self.recall_vnum: int = int(c.get("recall_vnum", 1730))
        self.platinum: int = int(c.get("platinum", 0))
        self.electrum: int = int(c.get("electrum", 0))
        self.bank_copper: int = int(c.get("bank_copper", 0))
        self.xp_multiplier: float = max(0.1, float(xp_multiplier))
        self.bleed_1716_title: bool = bool(bleed_1716_title)
        self.fast_light_ticks: Optional[int] = fast_light_ticks
        self.dualclass_history: list[dict[str, Any]] = []
        self.saved_first_class_skills: dict[str, int] = {}
        self.is_dualclassed: bool = bool(c.get("is_dualclassed", False))
        self.poisoned: bool = bool(c.get("poisoned", False))
        self.blinded: bool = bool(c.get("blinded", False))
        self.corpse_expires_at: Optional[float] = None
        self.light_ticks_left: int = int(fast_light_ticks if fast_light_ticks is not None else 50)
        self.bowed_to_hilorex: bool = False
        self.smithy_weapon_issued: bool = False
        self.drarec_paid: bool = False
        self.respawns_disabled: bool = False

        self.room_meta: dict[int, DoDRoomProvenance] = {}
        self.chest_items_by_vnum: dict[int, list[SimItem]] = {}
        self.bag_items_map: dict[str, list[SimItem]] = {}
        self.room_respawn_templates: dict[int, list[dict[str, Any]]] = {}
        self.poison_inflicting_mobs: set[str] = {"slime creature", "venomous spider"}
        self.fever_inflicting_mobs: set[str] = {"mischievous rat"}
        self.foul_room_mobs: dict[int, int] = {}

        # Active starter/progression quests mirrored into DoD quest table
        self.dod_quests: dict[str, dict[str, Any]] = {
            "Kill Yigos": {
                "area": "Hobgoblin Keep",
                "target_mob": "Yigos",
                "complete": False,
                "reward_xp": 600,
                "reward_cp": 300,
                "provenance": "help_documented",
            },
            "Assist Serran": {
                "area": "Lost Civilization",
                "target_mob": "a lizardman warrior",
                "complete": False,
                "reward_xp": 1500,
                "reward_cp": 800,
                "provenance": "help_documented",
            },
            "Find and Slay Kaekor": {
                "area": "Towers Pentad",
                "target_mob": "Kaekor",
                "complete": False,
                "reward_xp": 3500,
                "reward_cp": 1500,
                "provenance": "help_documented",
            },
            "Cleanse the Sewers": {
                "area": "Rock Tunnel Sewers",
                "target_mob": "The Rat King",
                "complete": False,
                "reward_xp": 4500,
                "reward_cp": 2000,
                "provenance": "help_documented",
            },
        }
        self._load_help_topics_from_egg()

    def _load_help_topics_from_egg(self) -> None:
        self.learned_help_lines.setdefault(
            "train",
            [
                "The TRAIN command is no longer functional; you must keep your assigned",
                "attributes and can modify them with objects.",
            ],
        )
        self.learned_help_lines.setdefault(
            "start",
            [
                "Go northeast twice to armor chest, northeast to Gurg smithy and say I need a weapon.",
                "At Hilorex bow for favor or say I need food (1 cp). Ankheg: 17, Adventurer's: 2.",
                "Magical Room (#1730) boosts mana regen. Complete Kill Yigos (Suggested Level: 5-8).",
            ],
        )
        self.learned_help_lines.setdefault(
            "recall",
            [
                "Syntax: recall [location#]",
                "Running recall without arguments displays possible recall locations and sets recall point.",
                "  1 -- Hilorex",
                "  2 -- Blackmoor Square",
            ],
        )
        self.learned_help_lines.setdefault(
            "dualclass",
            [
                "Syntax: dualclass now",
                "Lose all eq, save Class 1 skills, Class 2 max skill caps dropped by 10%.",
            ],
        )
        self.learned_help_lines.setdefault(
            "kill yigos",
            [
                "Hobgoblin Keep Quest: Defeat Yigos, commander of Hobgoblin Keep.",
                "Suggested Level : 5-8",
            ],
        )
        self.learned_help_lines.setdefault(
            "cleanse the sewers",
            [
                "Cleanse the Sewers: Slay The Rat King beneath Knat.",
                "Suggested Level : 20",
            ],
        )

    def add_dod_room(
        self,
        room: SimRoom,
        *,
        provenance: str,
        source_ref: str,
        is_bank: bool = False,
        is_norecall: bool = False,
        has_fountain: bool = False,
        mana_regen_boost: bool = False,
        requires_fly_up: bool = False,
        respawn_templates: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        if provenance not in VALID_EVIDENCE_PROVENANCE:
            raise ValueError(f"Invalid provenance tag: {provenance!r}")
        self.add_room(room)
        self.room_meta[room.vnum] = DoDRoomProvenance(
            vnum=room.vnum,
            provenance=provenance,
            source_ref=source_ref,
            is_bank=is_bank,
            is_norecall=is_norecall,
            has_fountain=has_fountain,
            mana_regen_boost=mana_regen_boost,
            requires_fly_up=requires_fly_up,
        )
        if respawn_templates:
            self.room_respawn_templates[room.vnum] = list(respawn_templates)

    # ------------------------------------------------------------------
    # Provenance & Persistence API
    # ------------------------------------------------------------------
    def get_world_provenance_report(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        rooms_by_area: dict[str, list[dict[str, Any]]] = {}
        for vnum, rm in sorted(self.rooms.items()):
            meta = self.room_meta.get(vnum)
            prov = meta.provenance if meta else "unknown"
            counts[prov] = counts.get(prov, 0) + 1
            rooms_by_area.setdefault(rm.area, []).append(
                {
                    "vnum": vnum,
                    "title": rm.title,
                    "provenance": prov,
                    "source_ref": meta.source_ref if meta else "unspecified",
                }
            )
        return {
            "total_rooms": len(self.rooms),
            "by_provenance": counts,
            "areas": rooms_by_area,
        }

    def to_snapshot_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "clock_now": float(self.clock()),
            "char_name": self.char_name,
            "race": self.race,
            "class_name": self.class_name,
            "level": self.level,
            "hp": self.hp,
            "hp_max": self.hp_max,
            "mana": self.mana,
            "mana_max": self.mana_max,
            "bp": self.bp,
            "bp_max": self.bp_max,
            "mv": self.mv,
            "mv_max": self.mv_max,
            "xp": self.xp,
            "xp_needed": self.xp_needed,
            "alignment": self.alignment,
            "mental_state": self.mental_state,
            "platinum": self.platinum,
            "gold": self.gold,
            "electrum": self.electrum,
            "silver": self.silver,
            "copper": self.copper,
            "bank_copper": self.bank_copper,
            "practices": self.practices,
            "trains": self.trains,
            "position": self.position,
            "current_vnum": self.current_vnum,
            "recall_vnum": self.recall_vnum,
            "inventory_max": self.inventory_max,
            "death_count": self.death_count,
            "corpse_vnum": self.corpse_vnum,
            "corpse_expires_at": self.corpse_expires_at,
            "corpse_items": [_serialize_item(x) for x in self.corpse_items],
            "equipped": {sl: _serialize_item(it) for sl, it in self.equipped.items()},
            "inventory": [_serialize_item(it) for it in self.inventory],
            "bag_items_map": {
                k: [_serialize_item(it) for it in items] for k, items in self.bag_items_map.items()
            },
            "chest_items_by_vnum": {
                str(v): [_serialize_item(it) for it in items]
                for v, items in self.chest_items_by_vnum.items()
            },
            "active_skills": dict(self.active_skills),
            "affects": list(self.affects),
            "poisoned": self.poisoned,
            "sleep_fever": self.sleep_fever,
            "light_ticks_left": self.light_ticks_left,
            "bowed_to_hilorex": self.bowed_to_hilorex,
            "smithy_weapon_issued": self.smithy_weapon_issued,
            "drarec_paid": self.drarec_paid,
            "is_dualclassed": self.is_dualclassed,
            "dualclass_history": list(self.dualclass_history),
            "saved_first_class_skills": dict(self.saved_first_class_skills),
            "dod_quests": {k: dict(v) for k, v in self.dod_quests.items()},
            "exits_state": {
                f"{v}:{d}": {"is_closed": bool(ex.is_closed), "is_locked": bool(ex.is_locked)}
                for v, rm in self.rooms.items()
                for d, ex in rm.exits.items()
                if ex.is_door or ex.is_locked or ex.is_closed
            },
            "room_floor": {
                str(v): list(rm.items_on_floor) for v, rm in self.rooms.items() if rm.items_on_floor
            },
        }

    def save_snapshot(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_snapshot_dict(), indent=2), encoding="utf-8")
        return p

    def load_snapshot_dict(self, snap: dict[str, Any]) -> None:
        if "clock_now" in snap:
            self.clock.set(float(snap["clock_now"]))
        for k in (
            "char_name",
            "race",
            "class_name",
            "level",
            "hp",
            "hp_max",
            "mana",
            "mana_max",
            "bp",
            "bp_max",
            "mv",
            "mv_max",
            "xp",
            "xp_needed",
            "alignment",
            "mental_state",
            "platinum",
            "gold",
            "electrum",
            "silver",
            "copper",
            "bank_copper",
            "practices",
            "trains",
            "position",
            "current_vnum",
            "recall_vnum",
            "inventory_max",
            "death_count",
            "corpse_vnum",
            "corpse_expires_at",
            "poisoned",
            "sleep_fever",
            "light_ticks_left",
            "bowed_to_hilorex",
            "smithy_weapon_issued",
            "drarec_paid",
            "is_dualclassed",
        ):
            if k in snap:
                setattr(self, k, snap[k])
        self.equipped = {
            sl: _deserialize_item(it) for sl, it in (snap.get("equipped") or {}).items()
        }
        self.inventory = [_deserialize_item(it) for it in (snap.get("inventory") or [])]
        self.corpse_items = [_deserialize_item(it) for it in (snap.get("corpse_items") or [])]
        self.bag_items_map = {
            k: [_deserialize_item(it) for it in items]
            for k, items in (snap.get("bag_items_map") or {}).items()
        }
        self.chest_items_by_vnum = {
            int(v): [_deserialize_item(it) for it in items]
            for v, items in (snap.get("chest_items_by_vnum") or {}).items()
        }
        if snap.get("active_skills"):
            self.active_skills = dict(snap["active_skills"])
        self.affects = list(snap.get("affects") or [])
        self.dualclass_history = list(snap.get("dualclass_history") or [])
        self.saved_first_class_skills = dict(snap.get("saved_first_class_skills") or {})
        if snap.get("dod_quests"):
            for qn, qd in snap["dod_quests"].items():
                self.dod_quests[qn] = dict(qd)
        for key, st in (snap.get("exits_state") or {}).items():
            v_str, d = key.split(":", 1)
            rm = self.rooms.get(int(v_str))
            if rm and d in rm.exits:
                rm.exits[d].is_closed = bool(st.get("is_closed"))
                rm.exits[d].is_locked = bool(st.get("is_locked"))
        for v_str, fl in (snap.get("room_floor") or {}).items():
            rm = self.rooms.get(int(v_str))
            if rm:
                rm.items_on_floor = list(fl)

    @classmethod
    def from_snapshot_file(cls, path: str | Path, **kwargs: Any) -> "DawnOfDemiseWorld":
        snap = json.loads(Path(path).read_text(encoding="utf-8"))
        w = build_dawn_of_demise_world(**kwargs)
        w.load_snapshot_dict(snap)
        return w

    # ------------------------------------------------------------------
    # Coinage & Formatting Helpers (DoD-authentic formats)
    # ------------------------------------------------------------------
    def total_copper_on_hand(self) -> int:
        return (
            self.platinum * 500
            + self.gold * 100
            + self.electrum * 50
            + self.silver * 10
            + self.copper
        )

    def deduct_copper_flexible(self, cost_cp: int) -> bool:
        total = self.total_copper_on_hand()
        if total < cost_cp:
            return False
        rem = total - cost_cp
        # Normalize cleanly into highest -> lowest coins while spending small coins cleanly
        self.platinum = rem // 500
        rem %= 500
        self.gold = rem // 100
        rem %= 100
        self.electrum = rem // 50
        rem %= 50
        self.silver = rem // 10
        self.copper = rem % 10
        return True

    def add_copper(self, cp: int) -> None:
        self.copper += max(0, int(cp))

    def effective_inventory_cap(self) -> int:
        extra = 0
        for it in list(self.inventory) + list(self.equipped.values()):
            if "bag of holding" in it.name.lower():
                extra = max(extra, 25)
            elif it.item_type == "bag":
                extra = max(extra, 10)
        return max(self.inventory_max, self.inventory_max + extra if extra > 0 else self.inventory_max)

    def format_prompt(self, *, wrapped: bool = False) -> str:
        align_word = (
            "fiendish"
            if self.alignment <= -700
            else ("evil" if self.alignment <= -350 else ("good" if self.alignment >= 350 else "neutral"))
        )
        vtag = f"<#{self.current_vnum}>"
        if self.fighting_mob is not None:
            pct = self.fighting_mob.hp / max(1, self.fighting_mob.hp_max)
            cond = (
                "in excellent condition"
                if pct > 0.90
                else ("has a few scratches" if pct > 0.65 else ("has quite a few wounds" if pct > 0.30 else "is in awful condition"))
            )
            return (
                f"<BOTF|{self.hp}/{self.hp_max}hp {self.mana}/{self.mana_max}m "
                f"{self.bp}/{self.bp_max}bp {self.mv}/{self.mv_max}mv {align_word} "
                f"{self.xp}/{self.xp_needed} day Opp:{cond} Room:{vtag}>"
            )
        return (
            f"[BOT|{self.hp}/{self.hp_max}hp {self.mana}/{self.mana_max}m "
            f"{self.bp}/{self.bp_max}bp {self.mv}/{self.mv_max}mv {align_word} "
            f"{self.xp}/{self.xp_needed} day Room:{vtag}  Style:E Flags:] >"
        )

    def _has_lit_light(self) -> bool:
        lt = self.equipped.get("light")
        return lt is not None and self.light_ticks_left > 0

    def _room_render_lines(self, vnum: int) -> list[str]:
        rm = self.rooms.get(vnum)
        if rm is None:
            return ["Void", "Nothingness.", "[Exits: none]"]
        if rm.is_dark and not self._has_lit_light():
            return ["It is pitch black ... ", "[Exits: none]"]
        title_shown = "Inside a Stone Building" if (vnum == 1716 and self.bleed_1716_title) else rm.title
        ex_names = " ".join(sorted(rm.exits.keys())) or "none"
        lines = [
            f"\x1b[1;36m{title_shown}\x1b[0m",
            rm.description,
            f"[Exits: {ex_names}]",
        ]
        meta = self.room_meta.get(vnum)
        if meta and meta.has_fountain:
            lines.append("     A sparkling stone fountain stands here.")
        if vnum in self.chest_items_by_vnum:
            lines.append("     A chest of armor rests against the wall.")
        for it in rm.items_on_floor:
            lines.append(f"     {it} lies here.")
        if self.corpse_vnum == vnum:
            lines.append(f"     The corpse of {self.char_name} lies here.")
        for m in rm.mobs:
            lines.append(f"     {m.name} is here.")
        return lines

    def _tick_hazards_and_timers(self) -> list[str]:
        extra: list[str] = []
        now = float(self.clock())
        # Corpse expiry (~15m real time)
        if self.corpse_vnum is not None and self.corpse_expires_at is not None and now >= self.corpse_expires_at:
            extra.append(f"The corpse of {self.char_name} decays into dust.")
            self.corpse_vnum = None
            self.corpse_items.clear()
            self.corpse_expires_at = None

        # Light burnout countdown
        if self.equipped.get("light") is not None and self.light_ticks_left > 0:
            self.light_ticks_left -= 1
            if self.light_ticks_left == 0:
                lt = self.equipped.pop("light")
                lt_clean = re.sub(r"^(?:a|an|the)\s+", "", lt.name, flags=re.IGNORECASE).strip()
                extra.append(f"Your {lt_clean} flickers and dies!")

        # Poison DoT tick
        if self.poisoned and self.fighting_mob is None:
            self.hp = max(1, self.hp - 4)
            extra.append("You shiver and suffer. You feel very sick.")

        # Respawn check in non-current rooms (or current room if depleted)
        if not self.respawns_disabled:
            for rv, templates in self.room_respawn_templates.items():
                rm = self.rooms.get(rv)
                if rm is not None and not rm.mobs and rv != self.current_vnum:
                    for tpl in templates:
                        rm.mobs.append(SimMob(**tpl))
        return extra

    def _award_xp_and_level_up(self, gained: int, out: list[str]) -> None:
        gain = max(1, int(round(gained * self.xp_multiplier)))
        self.xp += gain
        out.append(f"You receive {gain} experience points.")
        while self.xp >= self.xp_needed and self.level < 100:
            self.xp -= self.xp_needed
            self.level += 1
            self.xp_needed = xp_for_next_level(self.level)
            hp_gain = 14 if self.class_name.lower() in ("warrior", "paladin") else 10
            mana_gain = 18 if self.class_name.lower() in ("mage", "cleric", "psionicist", "druid") else 10
            self.hp_max += hp_gain
            self.hp = self.hp_max
            self.mana_max += mana_gain
            self.mana = self.mana_max
            self.bp_max += 2
            self.bp = self.bp_max
            self.mv_max += 8
            self.mv = self.mv_max
            self.practices += 3
            self.trains += 1
            out.append(f"You raise a level!! Welcome to level {self.level}.")

    def _process_command(self, cmd_clean: str) -> list[str]:
        tick_msgs = self._tick_hazards_and_timers()
        low = cmd_clean.lower()
        parts = low.split()
        verb = parts[0] if parts else ""
        arg = cmd_clean[len(verb) :].strip() if verb else ""

        # Allow natural regen boost in #1730 Magical Room even while standing
        meta = self.room_meta.get(self.current_vnum)
        if meta and meta.mana_regen_boost and self.fighting_mob is None:
            self.mana = min(self.mana_max, self.mana + 14)
            self.hp = min(self.hp_max, self.hp + 6)

        # Dualclass at level 100
        if verb == "dualclass":
            if "now" not in low:
                return self._finish_with_prompt(tick_msgs + ["Syntax: dualclass now"])
            if self.level < 100:
                return self._finish_with_prompt(tick_msgs + ["You must reach level 100 before dualclassing."])
            return self._finish_with_prompt(
                tick_msgs
                + [
                    "You step into the Chamber of Rebirth!",
                    "Choose your second class: Warrior Mage Cleric Thief Vampire Druid Ranger Paladin",
                ]
            )

        # Selecting second class during remort buffer
        if self.level == 100 and verb in ("warrior", "mage", "cleric", "thief", "vampire", "druid", "ranger", "paladin", "psionicist", "augurer", "assassin", "demon", "angel"):
            if verb == self.class_name.lower():
                return self._finish_with_prompt(tick_msgs + [f"You cannot dualclass into your own first class ({self.class_name})."])
            self.saved_first_class_skills = dict(self.active_skills)
            first_cls = self.class_name
            self.class_name = verb.title()
            self.dualclass_history.append({"from_class": first_cls, "to_class": self.class_name, "at_level": self.level})
            self.is_dualclassed = True
            self.level = 1
            self.xp = 0
            self.xp_needed = xp_for_next_level(1)
            self.equipped.clear()
            self.inventory.clear()
            self.active_skills = {"slash": 1, "dodge": 1, "cure light": 1}
            self.current_vnum = 1730
            self.recall_vnum = 1730
            self.practices = 5
            return self._finish_with_prompt(
                tick_msgs
                + [
                    f"You are reborn as a Level 1 {first_cls}/{self.class_name}!",
                    "All equipped gear has vanished, and Class 2 max skill caps are reduced by 10%.",
                ]
                + self._room_render_lines(1730)
            )

        # Exact bank commands (#80059 / #16894)
        if verb in ("balance", "deposit", "withdraw", "exchange"):
            if not (meta and meta.is_bank):
                return self._finish_with_prompt(tick_msgs + ["You must be in a bank to do that."])
            if verb == "balance":
                return self._finish_with_prompt(
                    tick_msgs + [f"In the bank : {self.bank_copper} copper pieces."]
                )
            if verb == "deposit":
                m_dep = re.match(r"^\s*(\d+)\s+(cp|sp|ep|gp|pp|copper|silver|electrum|gold|platinum)\s*$", arg, re.I)
                if not m_dep:
                    return self._finish_with_prompt(tick_msgs + ["Deposit how much and what coin?"])
                amt, coin = int(m_dep.group(1)), m_dep.group(2).lower()
                cp_val = amt * COIN_VALUES_CP[coin]
                if not self.deduct_copper_flexible(cp_val):
                    return self._finish_with_prompt(tick_msgs + ["You don't have that much money."])
                self.bank_copper += cp_val
                return self._finish_with_prompt(
                    tick_msgs + [f"You deposit {amt} {coin}. Balance: {self.bank_copper} copper."]
                )
            if verb == "withdraw":
                m_wd = re.match(r"^\s*(\d+)\s+(cp|sp|ep|gp|pp|copper|silver|electrum|gold|platinum)\s*$", arg, re.I)
                if not m_wd:
                    return self._finish_with_prompt(tick_msgs + ["Withdraw how much?"])
                amt, coin = int(m_wd.group(1)), m_wd.group(2).lower()
                cp_val = amt * COIN_VALUES_CP[coin]
                if self.bank_copper < cp_val:
                    return self._finish_with_prompt(tick_msgs + ["You don't have that much in the bank."])
                self.bank_copper -= cp_val
                self.add_copper(cp_val)
                return self._finish_with_prompt(
                    tick_msgs + [f"You withdraw {amt} {coin}. Remaining balance: {self.bank_copper} copper."]
                )
            if verb == "exchange":
                m_ex = re.match(
                    r"^\s*(\d+)\s+(cp|sp|ep|gp|pp|copper|silver|electrum|gold|platinum)\s+(?:to\s+|for\s+)?(cp|sp|ep|gp|pp|copper|silver|electrum|gold|platinum)\s*$",
                    arg,
                    re.I,
                )
                if not m_ex:
                    return self._finish_with_prompt(tick_msgs + ["Syntax: exchange <amount> <from_coin> <to_coin>"])
                amt = int(m_ex.group(1))
                c_from = m_ex.group(2).lower()
                c_to = m_ex.group(3).lower()
                cp_needed = amt * COIN_VALUES_CP[c_from]
                if self.total_copper_on_hand() < cp_needed:
                    return self._finish_with_prompt(tick_msgs + ["You don't have those coins."])
                return self._finish_with_prompt(
                    tick_msgs + [f"The teller exchanges {amt} {c_from} into {cp_needed // COIN_VALUES_CP[c_to]} {c_to}."]
                )

        # Gold / Worth
        if verb in ("gold", "worth"):
            tot_cp = self.total_copper_on_hand()
            if verb == "gold":
                return self._finish_with_prompt(
                    tick_msgs
                    + [
                        f"Gold: {self.gold}  Silver: {self.silver}  Copper: {self.copper}  Total Copper: {tot_cp}",
                        f"In the bank : {self.bank_copper} copper.",
                    ]
                )
            return self._finish_with_prompt(
                tick_msgs
                + [
                    f"Alignment : {self.alignment}   Hitroll : {4 + self.level // 3}   Damroll : {4 + self.level // 3}   Armor Class : {20 - self.level}",
                    f"Total Copper : {tot_cp}   In the bank : {self.bank_copper}",
                ]
            )

        # Score matching real DoD format (`GPTR2.txt`)
        if verb == "score":
            tot_cp = self.total_copper_on_hand()
            align_w = "fiendish" if self.alignment <= -700 else ("evil" if self.alignment < 0 else "good")
            return self._finish_with_prompt(
                tick_msgs
                + [
                    f"Name         : {self.char_name}",
                    f"Class        : {self.class_name}",
                    f"Race         : {self.race}",
                    "-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-",
                    f"Level        : {self.level:<10d} Alignment    : {align_w}",
                    f"Strength     : 16",
                    f"Dexterity    : 15",
                    f"Constitution : 14         Armor        : {20 - self.level}",
                    f"Intelligence : 17         Hitpoints    : {self.hp:5d} / {self.hp_max:5d}",
                    f"Wisdom       : 16         Mana         : {self.mana:5d} / {self.mana_max:5d}",
                    f"Charisma     : 13         Move         : {self.mv:5d} / {self.mv_max:5d}",
                    "-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-",
                    f"Experience   : {self.xp:,}     Total Copper : {tot_cp:,}      Glory : 0(0)",
                    f"Practices    : {self.practices}          Trains       : {self.trains}",
                    "-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-=-",
                    f"You are {self.position}.",
                ]
            )

        # Recall: bare recall shows list; `recall 1` -> #1730; `recall 2` -> #16928; norecall blocks!
        if verb in ("recall", "/", "myrlith"):
            if self.fighting_mob is not None:
                return self._finish_with_prompt(tick_msgs + ["No way! You are still fighting!"])
            if meta and meta.is_norecall and verb != "myrlith":
                return self._finish_with_prompt(tick_msgs + ["Nothing seems to happen."])
            if verb == "recall" and not arg:
                self.recall_vnum = 1730
                return self._finish_with_prompt(
                    tick_msgs
                    + [
                        "Possible recall locations:",
                        "  1 -- Hilorex",
                        "  2 -- Blackmoor Square",
                        "",
                        "Recall point set to: Hilorex",
                    ]
                )
            if verb == "recall" and arg.strip() in ("1", "hilorex"):
                self.current_vnum = 1730
                self.mv = max(0, self.mv - 10)
                return self._finish_with_prompt(tick_msgs + self._room_render_lines(1730))
            if verb == "recall" and arg.strip() in ("2", "blackmoor"):
                self.current_vnum = 16928
                self.mv = max(0, self.mv - 10)
                return self._finish_with_prompt(tick_msgs + self._room_render_lines(16928))
            if verb == "myrlith":
                self.current_vnum = 1730
                return self._finish_with_prompt(tick_msgs + self._room_render_lines(1730))
            self.current_vnum = self.recall_vnum
            self.mv = max(0, self.mv - 10)
            return self._finish_with_prompt(tick_msgs + self._room_render_lines(self.current_vnum))

        # Bow at Avatar of Hilorex (#1716)
        if verb == "bow":
            if self.current_vnum == 1716:
                self.bowed_to_hilorex = True
                self.hp = self.hp_max
                self.mana = self.mana_max
                if "bless" not in self.affects:
                    self.affects.append("bless")
                return self._finish_with_prompt(
                    tick_msgs
                    + [
                        "You bow deeply before Avatar of Hilorex.",
                        "Hilorex smiles warmly and touches your brow. You feel blessed and restored!",
                    ]
                )
            return self._finish_with_prompt(tick_msgs + ["You bow gracefully."])

        # Drink from fountain or waterskin
        if verb == "drink":
            if (not arg or "fountain" in arg.lower()) and meta and meta.has_fountain:
                self.thirsty_ticks = 0
                return self._finish_with_prompt(
                    tick_msgs + ["You drink from the clear sparkling fountain.", "You are no longer thirsty."]
                )
            return self._finish_with_prompt(tick_msgs + super()._process_command(cmd_clean)[:-1])

        # Look in chest / look in bag
        if verb in ("look", "l") and arg.lower().startswith("in "):
            cont = arg[3:].strip().lower()
            if "chest" in cont and self.current_vnum in self.chest_items_by_vnum:
                c_items = self.chest_items_by_vnum[self.current_vnum]
                if not c_items:
                    return self._finish_with_prompt(tick_msgs + ["a chest of armor is empty."])
                return self._finish_with_prompt(
                    tick_msgs + ["a chest of armor contains:"] + [f"( 4) {it.name}" for it in c_items]
                )
            bag_items = self.bag_items_map.get(cont)
            if bag_items is not None:
                return self._finish_with_prompt(
                    tick_msgs
                    + ([f"{cont} contains:"] + [f"( 1) {it.name}" for it in bag_items] if bag_items else [f"{cont} is empty."])
                )

        # Get from chest / bag + enforce DoD 5-item inventory limit unless bag expands
        if verb == "get":
            m_from = re.match(r"^\s*(.+?)\s+(?:from\s+)?(chest|backpack|bag|holding)\s*$", arg, re.I)
            if m_from:
                item_q = m_from.group(1).strip().lower()
                cont_q = m_from.group(2).strip().lower()
                if "chest" in cont_q and self.current_vnum in self.chest_items_by_vnum:
                    c_items = self.chest_items_by_vnum[self.current_vnum]
                    for idx, cit in enumerate(c_items):
                        if item_q == "all" or item_q in cit.name.lower() or item_q in cit.keyword.lower():
                            if len(self.inventory) >= self.effective_inventory_cap():
                                return self._finish_with_prompt(tick_msgs + [f"{cit.name}: you can't carry that many items."])
                            taken = c_items.pop(idx)
                            self.inventory.append(taken)
                            return self._finish_with_prompt(tick_msgs + [f"You get {taken.name} from a small iron chest."])
                    return self._finish_with_prompt(tick_msgs + ["You see nothing like that in the chest."])
                for bname, bitems in self.bag_items_map.items():
                    if cont_q in bname:
                        for idx, bit in enumerate(bitems):
                            if item_q == "all" or item_q in bit.name.lower() or item_q in bit.keyword.lower():
                                taken = bitems.pop(idx)
                                self.inventory.append(taken)
                                return self._finish_with_prompt(tick_msgs + [f"You get {taken.name} from {bname}."])
            if len(self.inventory) >= self.effective_inventory_cap() and "corpse" not in low:
                return self._finish_with_prompt(tick_msgs + ["You can't carry that many items."])

        # Put <item> <bag> (also works when blind / unlit!)
        if verb == "put":
            toks = arg.split()
            if len(toks) >= 2:
                item_kw, bag_kw = toks[0], toks[-1]
                bag = self._find_inventory_match(bag_kw, item_type="bag")
                if bag is not None:
                    item = self._pop_inventory_match(item_kw)
                    if item is not None:
                        bkey = bag.keyword.lower()
                        self.bag_items_map.setdefault(bkey, []).append(item)
                        bag.contents.append(item.name)
                        return self._finish_with_prompt(tick_msgs + [f"You put {item.name} in {bag.name}."])

        # Quaff potion (handles heal + cure poison!)
        if verb == "quaff":
            item = self._pop_inventory_match(arg, item_type="potion")
            if item is None:
                return self._finish_with_prompt(tick_msgs + ["You do not have that potion."])
            if "poison" in item.name.lower() or "cure poison" in item.spell.lower():
                self.poisoned = False
                self.sleep_fever = False
                return self._finish_with_prompt(tick_msgs + [f"You quaff {item.name}.", "A warm feeling runs through your body.", "You feel better! The poison leaves your veins."])
            heal_amt = 65
            self.hp = min(self.hp_max, self.hp + heal_amt)
            return self._finish_with_prompt(tick_msgs + [f"You quaff {item.name}.", "A warm feeling fills your body.", f"You recover {heal_amt} hitpoints."])

        # Starter Smithy Gurg (`say I need a weapon`) & Hilorex Food (`say I need food`)
        if verb == "say":
            if self.current_vnum == 1732 and "weapon" in low:
                if self.smithy_weapon_issued:
                    return self._finish_with_prompt(
                        tick_msgs + [f"You say '{arg}'", "Gurg says 'You already received your starter weapon!'"]
                    )
                if len(self.inventory) >= self.effective_inventory_cap():
                    return self._finish_with_prompt(
                        tick_msgs + [f"You say '{arg}'", "Gurg grunts 'Free a hand first!'"]
                    )
                self.smithy_weapon_issued = True
                wpn = SimItem(
                    name="Gurg's starter shortsword",
                    keyword="shortsword",
                    item_type="weapon",
                    slot="wield",
                    level=1,
                    hitroll=2,
                    damroll=3,
                    identified=True,
                )
                self.inventory.append(wpn)
                return self._finish_with_prompt(
                    tick_msgs
                    + [
                        f"You say '{arg}'",
                        "Gurg grunts and hammers out a blade.",
                        f"Gurg gives you {wpn.name}.",
                    ]
                )
            if self.current_vnum == 1716 and "food" in low:
                if not self.deduct_copper_flexible(1):
                    return self._finish_with_prompt(tick_msgs + ["Hilorex says 'It costs 1 copper piece.'"])
                food = SimItem(name="a crusty loaf of bread", keyword="bread", item_type="food", price_copper=1)
                self.inventory.append(food)
                return self._finish_with_prompt(
                    tick_msgs
                    + [
                        f"You say '{arg}'",
                        "Avatar of Hilorex hands you a crusty loaf of bread for 1 copper piece.",
                    ]
                )

        # Ferry passage: `give 50 cp drarec` at #2282
        if verb == "give":
            if self.current_vnum == 2282 and "drarec" in low:
                m_amt = re.search(r"(\d+)\s*(cp|copper|sp|silver|gp|gold)?", low)
                coin_mult = COIN_VALUES_CP.get((m_amt.group(2) or "cp") if m_amt else "cp", 1)
                paid = int(m_amt.group(1)) * coin_mult if m_amt else 0
                if paid < 50 or not self.deduct_copper_flexible(paid):
                    return self._finish_with_prompt(
                        tick_msgs + ["Captain Drarec shakes his head, 'Fifty copper coins for passage to Blackmoor!'"]
                    )
                self.drarec_paid = True
                self.current_vnum = 50800
                return self._finish_with_prompt(
                    tick_msgs
                    + [
                        f"You give Captain Drarec {paid} copper coins.",
                        "Captain Drarec guides Maidens Voyage across the Sea of Dispayre!",
                    ]
                    + self._room_render_lines(50800)
                )

        # Shop `list` / `buy` / `sell` supporting copper/silver/gold DoD format
        if verb == "list":
            rm = self.rooms.get(self.current_vnum)
            sk = next((m for m in (rm.mobs if rm else []) if m.is_shopkeeper), None)
            if sk is None:
                return self._finish_with_prompt(tick_msgs + ["You can't do that here."])
            out = ["[Lv Price] Item"]
            for it in sk.shop_inventory:
                p_cp = int(it.get("price_copper") or int(it.get("price", 50)) * 100)
                out.append(f"[{int(it.get('level', 1)):2d} {p_cp:5d} cp] {it['name']}")
            return self._finish_with_prompt(tick_msgs + out)

        if verb == "buy":
            rm = self.rooms.get(self.current_vnum)
            sk = next((m for m in (rm.mobs if rm else []) if m.is_shopkeeper), None)
            if sk is None:
                return self._finish_with_prompt(tick_msgs + ["You can't do that here."])
            q_buy = arg.strip().strip("'\"").lower()
            for entry in sk.shop_inventory:
                e_name = entry["name"].lower()
                e_kw = str(entry.get("keyword", "")).lower()
                if q_buy and (q_buy in e_name or q_buy == e_kw or any(tok in e_name for tok in q_buy.split() if len(tok) >= 3)):
                    p_cp = int(entry.get("price_copper") or int(entry.get("price", 50)) * 100)
                    if not self.deduct_copper_flexible(p_cp):
                        return self._finish_with_prompt(tick_msgs + ["You can't afford it."])
                    new_it = SimItem(
                        name=entry["name"],
                        keyword=entry.get("keyword", q_buy),
                        item_type=entry.get("item_type", "potion"),
                        slot=entry.get("slot", "hold"),
                        level=int(entry.get("level", 1)),
                        hitroll=int(entry.get("hitroll", 0)),
                        damroll=int(entry.get("damroll", 0)),
                        ac=int(entry.get("ac", 0)),
                        spell=str(entry.get("spell", "")),
                        identified=True,
                        price_copper=p_cp,
                    )
                    if new_it.item_type == "light":
                        self.light_ticks_left = int(self.fast_light_ticks or 50)
                    self.inventory.append(new_it)
                    return self._finish_with_prompt(tick_msgs + [f"You buy {entry['name']} for {p_cp} copper."])
            return self._finish_with_prompt(tick_msgs + ["The shopkeeper doesn't sell that."])

        if verb == "sell":
            rm = self.rooms.get(self.current_vnum)
            sk = next((m for m in (rm.mobs if rm else []) if m.is_shopkeeper), None)
            if sk is None:
                return self._finish_with_prompt(tick_msgs + ["You can't do that here."])
            it = self._pop_inventory_match(arg.strip().strip("'\""))
            if it is None:
                return self._finish_with_prompt(tick_msgs + ["You don't have that item."])
            payout = max(5, it.price_copper // 2)
            self.add_copper(payout)
            return self._finish_with_prompt(tick_msgs + [f"You sell {it.name} for {payout} copper coins."])

        # Authentic DoD `consider` 2-part Experience + Strength text
        if verb in ("consider", "con"):
            rm = self.rooms.get(self.current_vnum)
            m = self._find_room_mob(rm, arg)
            if m is None:
                return self._finish_with_prompt(tick_msgs + ["Consider killing whom?"])
            diff = m.level - self.level
            if diff <= -4:
                exp_line = "You are far more experienced than them."
                str_line = "They are naked and weaponless compared to you."
            elif diff <= -2:
                exp_line = "You are more experienced than them."
                str_line = "They are somewhat weaker than you."
            elif diff <= 1:
                exp_line = "They are about as experienced as you."
                str_line = "The perfect match!"
            elif diff <= 3:
                exp_line = "They are slightly more experienced than you."
                str_line = "You might need a little luck."
            else:
                exp_line = "They are far more experienced than you!"
                str_line = "Death will thank you for your gift."
            return self._finish_with_prompt(tick_msgs + [exp_line, str_line])

        # Quests command matching GPTR2.txt table
        if verb == "quests":
            lines = [
                "Quest Name                | Area                                   | Complete",
                "--------------------------+----------------------------------------+------------",
            ]
            for qn, qd in self.dod_quests.items():
                comp = "Yes" if qd.get("complete") else "No"
                lines.append(f"{qn:<26}| {qd['area']:<39}| {comp}")
            return self._finish_with_prompt(tick_msgs + lines)

        # Drop item
        if verb == "drop":
            it = self._pop_inventory_match(arg)
            if it is None:
                return self._finish_with_prompt(tick_msgs + ["You don't have that item."])
            rm = self.rooms.get(self.current_vnum)
            if rm is not None:
                rm.items_on_floor.append(it.name)
            return self._finish_with_prompt(tick_msgs + [f"You drop {it.name}."])

        # Commands / Help / Slist / Hlist matching DoD MUD format
        if verb == "commands":
            return self._finish_with_prompt(
                tick_msgs
                + [
                    "north  south  east  west  up  down  look  score  inventory  equipment",
                    "consider  kill  flee  rest  sleep  stand  wake  practice  train",
                    "list  buy  sell  deposit  withdraw  exchange  balance  quests  recall",
                ]
            )

        if verb == "slist":
            cls_q = (arg or self.class_name or "warrior").strip().title()
            return self._finish_with_prompt(
                tick_msgs
                + [
                    f"Skills and Spells for {cls_q}:",
                    "Level  1: slash              (skill, weapon)",
                    "Level  2: dodge              (skill, defense)",
                    "Level  5: parry              (skill, defense)",
                ]
            )

        if verb == "hlist":
            toks_h = arg.split()
            lo_h = int(toks_h[0]) if len(toks_h) >= 1 and toks_h[0].isdigit() else 0
            hi_h = int(toks_h[1]) if len(toks_h) >= 2 and toks_h[1].isdigit() else 100
            return self._finish_with_prompt(
                tick_msgs
                + [
                    f"Help Topics in level range {lo_h} to {hi_h}:",
                    "  0 SCORE INVENTORY EQUIPMENT PRACTICE TRAIN",
                    "  0 RECALL QUESTS AREAS HELP DUALCLASS",
                    "2 pages found.",
                ]
            )

        if verb == "help":
            topic = arg.strip("'\"").lower()
            if topic in self.learned_help_lines:
                return self._finish_with_prompt(tick_msgs + self.learned_help_lines[topic])
            return self._finish_with_prompt(
                tick_msgs
                + [
                    f"-= {topic.upper() or 'GENERAL'} =-",
                    f"Syntax: {topic or 'help'}",
                    f"Dawn of Demise help reference for {topic or 'general commands'}.",
                ]
            )

        # Light equip resets fuel if fresh light
        if verb in ("wear", "wield", "hold"):
            cand = self._find_inventory_match(arg)
            if cand and cand.item_type == "light":
                self.light_ticks_left = max(self.light_ticks_left, int(self.fast_light_ticks or 50))

        # Wear / wield / combat / cast / open / unlock delegate cleanly while preserving tick_msgs & DoD XP/quests
        res = super()._process_command(cmd_clean)
        return tick_msgs + res[:-1] + [res[-1]]

    def _do_combat_round(self, action_verb: str) -> list[str]:
        mob = self.fighting_mob
        if mob is None:
            return ["They aren't here."]
        out: list[str] = []
        wpn = self.equipped.get("wield")
        wpn_bonus = (wpn.damroll if wpn else 0) + (wpn.hitroll if wpn else 0)
        base_dmg = 18 + self.level * 5 + wpn_bonus * 2
        if "bless" in self.affects:
            base_dmg += 4
        if action_verb in ("feed", "drain"):
            self.bp = min(self.bp_max, self.bp + 12)
            base_dmg = max(14, base_dmg // 2)
            out.append(f"You drain life energy from {mob.name}!")
        dmg = base_dmg + (self.rng.randint(-3, 5) if self.chaos_mode else 0)
        mob.hp -= max(1, dmg)
        if mob.hp <= 0:
            out.append(f"Your slash *** ANNIHILATE *** {mob.name}!")
            out.append(f"{mob.name} is DEAD!!")
            self._award_xp_and_level_up(mob.xp_value, out)
            if mob.gold_coins > 0:
                self.gold += mob.gold_coins
                out.append(f"You get {mob.gold_coins} gold pieces from the corpse of {mob.name}.")
            for li in mob.loot_items:
                is_key = "key" in li.lower()
                is_bag = "backpack" in li.lower() or "bag" in li.lower()
                if len(self.inventory) < self.effective_inventory_cap():
                    self.inventory.append(
                        SimItem(
                            name=li,
                            keyword=li.split()[-1].strip(".,"),
                            item_type="key" if is_key else ("bag" if is_bag else "armor"),
                            slot="hold" if is_key else ("about" if is_bag else "shield"),
                            identified=is_key or is_bag,
                        )
                    )
                    out.append(f"You get {li} from the corpse of {mob.name}.")
                else:
                    rm_cur = self.rooms.get(self.current_vnum)
                    if rm_cur:
                        rm_cur.items_on_floor.append(li)
                    out.append(f"{li} falls to the ground from the corpse of {mob.name}.")
            # Auto-complete DoD quests when named target dies
            for qn, qd in self.dod_quests.items():
                if not qd.get("complete") and qd["target_mob"].lower() in mob.name.lower():
                    qd["complete"] = True
                    self.add_copper(int(qd.get("reward_cp", 0)))
                    out.append(f"You have completed the quest '{qn}'!")
                    self._award_xp_and_level_up(int(qd.get("reward_xp", 200)), out)
            rm = self.rooms.get(self.current_vnum)
            if rm and mob in rm.mobs:
                rm.mobs.remove(mob)
            self.fighting_mob = None
            self.position = "standing"
            return out

        verb_word = "EVISCERATES" if dmg >= 30 else ("mauls" if dmg >= 15 else "hits")
        out.append(f"Your slash {verb_word} {mob.name}!")
        out.extend(self._execute_mob_counterattack(mob))
        return out

    def _execute_mob_counterattack(self, mob: SimMob, *, allow_stun: bool = True) -> list[str]:
        out = super()._execute_mob_counterattack(mob, allow_stun=allow_stun)
        if self.hp > 0:
            m_low = mob.name.lower()
            if any(p in m_low for p in self.poison_inflicting_mobs) and not self.poisoned:
                self.poisoned = True
                out.append("You feel very sick.")
            if any(f in m_low for f in self.fever_inflicting_mobs) and not self.sleep_fever:
                self.sleep_fever = True
                out.append("You catch a burning fever!")
        if self.corpse_vnum is not None and self.corpse_expires_at is None:
            self.corpse_expires_at = float(self.clock()) + 900.0
        return out


# ----------------------------------------------------------------------
# Builder: Evidence-Backed Persistent Dawn of Demise World Map
# ----------------------------------------------------------------------
def _connect_bidir(
    rooms_map: dict[int, SimRoom],
    a: int,
    dir_ab: str,
    b: int,
    dir_ba: str,
    **exit_kwargs: Any,
) -> None:
    rooms_map[a].exits[dir_ab] = SimExit(direction=dir_ab, to_vnum=b, **exit_kwargs)
    rooms_map[b].exits[dir_ba] = SimExit(direction=dir_ba, to_vnum=a)


def build_dawn_of_demise_world(
    *,
    seed: int = 4242,
    clock: Optional[FakeClock] = None,
    chaos_mode: bool = False,
    initial_char: Optional[dict[str, Any]] = None,
    xp_multiplier: float = 1.0,
    bleed_1716_title: bool = False,
    fast_light_ticks: Optional[int] = None,
) -> DawnOfDemiseWorld:
    """Build the persistent multi-region Dawn of Demise world with provenance tags."""
    w = DawnOfDemiseWorld(
        seed=seed,
        clock=clock,
        chaos_mode=chaos_mode,
        initial_char=initial_char,
        xp_multiplier=xp_multiplier,
        bleed_1716_title=bleed_1716_title,
        fast_light_ticks=fast_light_ticks,
    )
    rms: dict[int, SimRoom] = {}

    def reg(
        vnum: int,
        title: str,
        area: str,
        desc: str,
        *,
        prov: str,
        src: str,
        mobs: Optional[list[SimMob]] = None,
        respawn: Optional[list[dict[str, Any]]] = None,
        is_dark: bool = False,
        is_no_combat: bool = False,
        is_limbo: bool = False,
        is_bank: bool = False,
        is_norecall: bool = False,
        has_fountain: bool = False,
        mana_regen_boost: bool = False,
        items_on_floor: Optional[list[str]] = None,
    ) -> SimRoom:
        rm = SimRoom(
            vnum=vnum,
            title=title,
            area=area,
            description=desc,
            mobs=list(mobs or []),
            items_on_floor=list(items_on_floor or []),
            is_dark=is_dark,
            is_no_combat=is_no_combat,
            is_limbo=is_limbo,
        )
        rms[vnum] = rm
        w.add_dod_room(
            rm,
            provenance=prov,
            source_ref=src,
            is_bank=is_bank,
            is_norecall=is_norecall,
            has_fountain=has_fountain,
            mana_regen_boost=mana_regen_boost,
            respawn_templates=respawn,
        )
        return rm

    # ---- Limbo #2 ----
    reg(2, "Limbo", "Limbo", "You float in a formless void. Type 'myrlith' to return.", prov="observed", src="GPTR.txt #2", is_limbo=True, is_no_combat=True)

    # ---- Academy of Hilorex (#1729-#1732, #1716) ----
    reg(
        1730,
        "Magical Room",
        "Academy of Hilorex",
        "This small room appears to be a simple man-made cave swirling with arcane warmth.",
        prov="observed",
        src="kzi.txt/GPTR2.txt #1730",
        is_no_combat=True,
        mana_regen_boost=True,
    )
    reg(
        1716,
        "Avatar of Hilorex",
        "Academy of Hilorex",
        "A serene stone shrine dedicated to Hilorex stands here with a clear fountain.",
        prov="cartobot_observed",
        src="egg.txt HELP START & cartobot #1716",
        is_no_combat=True,
        has_fountain=True,
        mobs=[SimMob(name="Avatar of Hilorex", keywords=["hilorex", "avatar"], level=100, hp=9999, hp_max=9999)],
    )
    reg(
        1731,
        "Plain Underground Room, before the Smithy",
        "Academy of Hilorex",
        "Smoke drifts from a smithy northeast. A small iron chest sits near the wall.",
        prov="observed",
        src="kzi.txt/bootstrap.py #1731",
        is_no_combat=True,
    )
    w.chest_items_by_vnum[1731] = [
        SimItem(name="The Helm of Hilorex", keyword="helm", item_type="armor", slot="head", ac=-3),
        SimItem(name="The Shield of Hilorex", keyword="shield", item_type="armor", slot="shield", ac=-4),
        SimItem(name="The Vest of Hilorex", keyword="vest", item_type="armor", slot="body", ac=-5),
        SimItem(name="The Gauntlets of Hilorex", keyword="gauntlets", item_type="armor", slot="hands", ac=-2),
        SimItem(name="A brass lantern", keyword="lantern", item_type="light", slot="light"),
    ]
    reg(
        1732,
        "Hilorex's Smithy",
        "Academy of Hilorex",
        "Heat radiates from Gurg's glowing forge.",
        prov="cartobot_observed",
        src="egg.txt HELP START & bootstrap #1732",
        is_no_combat=True,
        mobs=[SimMob(name="Gurg, the cyclopean blacksmith", keywords=["gurg", "blacksmith"], level=80, hp=5000, hp_max=5000)],
    )
    reg(
        1729,
        "Training Room",
        "Academy of Hilorex",
        "Training dummies and practice mats line the hall around Oleidon.",
        prov="observed",
        src="GPT3.txt #1729",
        is_no_combat=True,
        mobs=[SimMob(name="Oleidon, the Academy Trainer", keywords=["oleidon", "trainer"], level=60, hp=4000, hp_max=4000, is_trainer=True)],
    )

    _connect_bidir(rms, 1730, "northeast", 1716, "southwest")
    _connect_bidir(rms, 1716, "northeast", 1731, "southwest")
    _connect_bidir(rms, 1731, "northeast", 1732, "southwest")
    _connect_bidir(rms, 1716, "northwest", 1729, "southeast")

    # ---- Hobgoblin Keep (Lv 1-10) ----
    _orc_thief_tpl = {"name": "An orc thief", "keywords": ["orc", "thief"], "level": 2, "hp": 32, "hp_max": 32, "avg_dmg": 3, "max_dmg": 5, "xp_value": 450, "gold_coins": 5}
    _hob_sgt_tpl = {"name": "A hobgoblin sergeant", "keywords": ["hobgoblin", "sergeant"], "level": 4, "hp": 52, "hp_max": 52, "avg_dmg": 6, "max_dmg": 9, "xp_value": 750, "loot_items": ["a wooden buckler"], "gold_coins": 12}
    _gorstal_tpl = {"name": "Gorstal, the hobgoblin captain", "keywords": ["gorstal", "captain"], "level": 5, "hp": 80, "hp_max": 80, "avg_dmg": 8, "max_dmg": 12, "xp_value": 1200, "loot_items": ["a black key", "an iron helmet"], "gold_coins": 25}
    _yigos_tpl = {"name": "Yigos, the hobgoblin commander", "keywords": ["yigos", "commander"], "level": 6, "hp": 110, "hp_max": 110, "avg_dmg": 10, "max_dmg": 15, "xp_value": 2000, "is_boss": True, "loot_items": ["Yigos' shield"], "gold_coins": 60}

    reg(1607, "Hobgoblin Keep Gate", "Hobgoblin Keep", "Heavy iron-bound doors guard the southern keep of Myrlith.", prov="help_documented", src="egg.txt HOBGOBLIN KEEP & KILL YIGOS")
    reg(1608, "Keep West Guardroom", "Hobgoblin Keep", "Scratched stone walls smell of lamp oil and sneaking orcs.", prov="cartobot_observed", src="cartobot Keep ladder", mobs=[SimMob(**_orc_thief_tpl)], respawn=[_orc_thief_tpl])
    reg(1609, "Hobgoblin Barracks", "Hobgoblin Keep", "Bunks and rusty spears fill the noisy barracks.", prov="cartobot_observed", src="cartobot Keep mobs", mobs=[SimMob(**_hob_sgt_tpl)], respawn=[_hob_sgt_tpl])
    reg(1610, "Captain's Quarters", "Hobgoblin Keep", "Gorstal inspects pilfered iron keys beside a heavy desk.", prov="cartobot_observed", src="cartobot/dodbot.py Gorstal black key", mobs=[SimMob(**_gorstal_tpl)], respawn=[_gorstal_tpl])
    reg(1690, "Keep Vault Corridor", "Hobgoblin Keep", "A reinforced oak door bars passage east into the commander's sanctum.", prov="cartobot_observed", src="Keep locked door #1690->#1712")
    reg(1712, "Commander's Sanctum", "Hobgoblin Keep", "Maps of the Isle of Myrlith cover Yigos' war table.", prov="help_documented", src="egg.txt KILL YIGOS", mobs=[SimMob(**_yigos_tpl)], respawn=[_yigos_tpl])
    reg(
        1691,
        "Eastern Burrow",
        "Hobgoblin Keep",
        "Chitinous acid scars cut deep into the eastern Keep stone.",
        prov="help_documented",
        src="egg.txt HELP START/KILL YIGOS Ankheg Lv17",
        mobs=[SimMob(name="An ankheg", keywords=["ankheg"], level=17, hp=420, hp_max=420, avg_dmg=34, max_dmg=52, xp_value=1900, is_boss=True)],
    )

    _connect_bidir(rms, 1716, "north", 1607, "south")
    _connect_bidir(rms, 1607, "west", 1608, "east")
    _connect_bidir(rms, 1608, "north", 1609, "south")
    _connect_bidir(rms, 1609, "north", 1610, "south")
    _connect_bidir(rms, 1609, "east", 1690, "west")
    rms[1690].exits["east"] = SimExit("east", 1712, is_door=True, is_closed=True, is_locked=True, key_name="a black key")
    rms[1712].exits["west"] = SimExit("west", 1690)
    _connect_bidir(rms, 1607, "east", 1691, "west")

    # ---- Town of Knat & Myrlith Pier (#80000+, #2282) ----
    reg(
        80000,
        "Knat Town Square",
        "Town of Knat",
        "Cobblestone streets cross before the hall of Elder Lara.",
        prov="cartobot_observed",
        src="cartobot/dodbot.py #80000",
        is_no_combat=True,
        has_fountain=True,
        mobs=[SimMob(name="Lara, Town Elder of Knat", keywords=["lara", "elder"], level=50, hp=3000, hp_max=3000, is_npc_clerk=True, clerk_phrase="quest")],
    )
    reg(
        80059,
        "First Bank of Knat",
        "Town of Knat",
        "Laris tends heavy iron ledgers behind a bronze teller grille.",
        prov="cartobot_observed",
        src="cartobot #80059 Banker Laris",
        is_no_combat=True,
        is_bank=True,
        mobs=[SimMob(name="Laris the Banker", keywords=["laris", "banker"], level=50, hp=3000, hp_max=3000)],
    )
    reg(
        80060,
        "Nestor's Bookshop",
        "Town of Knat",
        "Shelves of leather tomes, lanterns, and recall scrolls surround Nestor.",
        prov="cartobot_observed",
        src="cartobot Nestor Bookshop",
        is_no_combat=True,
        mobs=[
            SimMob(
                name="Nestor the Bookseller",
                keywords=["nestor", "bookseller", "shopkeeper"],
                level=50,
                hp=3000,
                hp_max=3000,
                is_shopkeeper=True,
                shop_inventory=[
                    {"name": "a scroll reading 'wehesl'", "keyword": "wehesl", "item_type": "scroll", "spell": "heal", "level": 1, "price_copper": 15},
                    {"name": "a scroll of recall", "keyword": "recall", "item_type": "scroll", "level": 1, "price_copper": 150},
                    {"name": "a bright torch", "keyword": "torch", "item_type": "light", "slot": "light", "level": 1, "price_copper": 10},
                ],
            )
        ],
    )
    reg(
        80061,
        "Knat Provisioner",
        "Town of Knat",
        "Barrels of fresh bread, waterskins, and torches smell warm.",
        prov="cartobot_observed",
        src="cartobot <=12cp cheap food shop",
        is_no_combat=True,
        mobs=[
            SimMob(
                name="Knat Provisioner",
                keywords=["provisioner", "shopkeeper"],
                level=50,
                hp=3000,
                hp_max=3000,
                is_shopkeeper=True,
                shop_inventory=[
                    {"name": "a sweet pear", "keyword": "pear", "item_type": "food", "level": 1, "price_copper": 8},
                    {"name": "a leather waterskin", "keyword": "waterskin", "item_type": "water", "level": 1, "price_copper": 12},
                    {"name": "a glowing lantern", "keyword": "lantern", "item_type": "light", "slot": "light", "level": 1, "price_copper": 40},
                    {"name": "a sturdy leather backpack", "keyword": "backpack", "item_type": "bag", "slot": "about", "level": 1, "price_copper": 50},
                    {"name": "a healing potion", "keyword": "potion", "item_type": "potion", "spell": "heal", "level": 1, "price_copper": 120},
                ],
            )
        ],
    )
    _knat_mob_tpl = {"name": "a stray plains hound", "keywords": ["hound", "plains hound"], "level": 8, "hp": 110, "hp_max": 110, "avg_dmg": 12, "max_dmg": 16, "xp_value": 1600, "gold_coins": 20}
    reg(80010, "Knat North Road", "Town of Knat", "Guards patrol near the stone archway.", prov="cartobot_observed", src="cartobot Knat guard exclusion", mobs=[SimMob(name="A Knat city guard", keywords=["guard"], level=35, hp=2500, hp_max=2500), SimMob(**_knat_mob_tpl)], respawn=[_knat_mob_tpl])
    reg(
        2282,
        "Isle of Myrlith Pier",
        "Isle of Myrlith",
        "Salt spray washes over weathered planks where Captain Drarec anchors Maidens Voyage.",
        prov="cartobot_observed",
        src="cartobot Drarec ferry #2282",
        is_no_combat=True,
        mobs=[SimMob(name="Captain Drarec", keywords=["drarec", "captain"], level=60, hp=4000, hp_max=4000)],
    )

    _connect_bidir(rms, 1607, "north", 80000, "south")
    _connect_bidir(rms, 80000, "east", 80059, "west")
    _connect_bidir(rms, 80000, "west", 80060, "east")
    _connect_bidir(rms, 80000, "southwest", 80061, "northeast")
    _connect_bidir(rms, 80000, "north", 80010, "south")
    _connect_bidir(rms, 80010, "east", 2282, "west")

    # ---- Blackmoor & Sea Crossing (#50800 -> #16928, shops, bank) ----
    reg(50800, "Blackmoor Harbor Pier", "Town of Blackmoor", "Tall masts sway above the busy mainland harbor.", prov="cartobot_observed", src="cartobot #50800 dock", is_no_combat=True)
    reg(
        16928,
        "Blackmoor Square",
        "Town of Blackmoor",
        "The grand marble fountain of Blackmoor anchors the southern plains.",
        prov="cartobot_observed",
        src="cartobot/dodbot.py MAINLAND_ANCHOR #16928",
        is_no_combat=True,
        has_fountain=True,
        mobs=[SimMob(name="Gwiadith, City Clerk", keywords=["gwiadith", "clerk"], level=60, hp=4000, hp_max=4000, is_npc_clerk=True, clerk_phrase="quest")],
    )
    reg(16894, "First Bank of Blackmoor", "Town of Blackmoor", "Vaulted marble counters gleam beneath gold chandeliers.", prov="cartobot_observed", src="cartobot #16894 bank", is_no_combat=True, is_bank=True)
    reg(
        16905,
        "Blackmoor Torch & Lanterns",
        "Town of Blackmoor",
        "Brass lanterns and pitch torches hang from iron hooks.",
        prov="cartobot_observed",
        src="cartobot #16905 light shop",
        is_no_combat=True,
        mobs=[
            SimMob(
                name="Blackmoor Lamplighter",
                keywords=["lamplighter", "shopkeeper"],
                level=50,
                hp=3000,
                hp_max=3000,
                is_shopkeeper=True,
                shop_inventory=[
                    {"name": "a bright torch", "keyword": "torch", "item_type": "light", "slot": "light", "level": 1, "price_copper": 15},
                    {"name": "a brass lantern", "keyword": "lantern", "item_type": "light", "slot": "light", "level": 1, "price_copper": 50},
                ],
            )
        ],
    )
    reg(
        17013,
        "Mystic Scribe of Blackmoor",
        "Town of Blackmoor",
        "Parchment scrolls and alchemy vials fill oak shelves.",
        prov="cartobot_observed",
        src="cartobot #17013 Mystic Scribe",
        is_no_combat=True,
        mobs=[
            SimMob(
                name="The Mystic Scribe",
                keywords=["scribe", "mystic", "shopkeeper"],
                level=50,
                hp=3000,
                hp_max=3000,
                is_shopkeeper=True,
                shop_inventory=[
                    {"name": "a scroll of recall", "keyword": "recall", "item_type": "scroll", "level": 1, "price_copper": 250},
                    {"name": "a scroll of flying", "keyword": "flying", "item_type": "scroll", "level": 5, "price_copper": 350},
                    {"name": "a potion of cure poison", "keyword": "poison", "item_type": "potion", "spell": "cure poison", "level": 1, "price_copper": 150},
                    {"name": "a potion of heal", "keyword": "heal", "item_type": "potion", "level": 10, "price_copper": 400},
                ],
            )
        ],
    )
    reg(
        17015,
        "Brilath's Bags & Packs",
        "Town of Blackmoor",
        "Fine stitched leather packs and enchanted bags line the counter.",
        prov="cartobot_observed",
        src="cartobot #17015 Brilath bag of holding",
        is_no_combat=True,
        mobs=[
            SimMob(
                name="Brilath the Outfitter",
                keywords=["brilath", "outfitter", "shopkeeper"],
                level=50,
                hp=3000,
                hp_max=3000,
                is_shopkeeper=True,
                shop_inventory=[
                    {"name": "a bag of holding", "keyword": "holding", "item_type": "bag", "slot": "about", "level": 1, "price_copper": 500},
                    {"name": "a sturdy leather backpack", "keyword": "backpack", "item_type": "bag", "slot": "about", "level": 1, "price_copper": 120},
                ],
            )
        ],
    )
    reg(16835, "Blackmoor Inn Gate", "Town of Blackmoor", "A scarred bouncer blocks trouble at the tavern steps.", prov="cartobot_observed", src="cartobot #16835 Bouncer", is_no_combat=True, mobs=[SimMob(name="Bouncer", keywords=["bouncer", "guard"], level=60, hp=4000, hp_max=4000)])

    _connect_bidir(rms, 50800, "north", 16928, "south")
    _connect_bidir(rms, 16928, "west", 16894, "east")
    _connect_bidir(rms, 16928, "east", 16905, "west")
    _connect_bidir(rms, 16928, "northeast", 17013, "southwest")
    _connect_bidir(rms, 16928, "northwest", 17015, "southeast")
    _connect_bidir(rms, 16928, "southeast", 16835, "northwest")
    rms[16835].exits["west"] = SimExit("west", 1716)

    # ---- Rock Tunnel Sewers (Lv 15-22, dark/poison/norecall) ----
    reg(90629, "Upper Sewer Pit", "Rock Tunnel Sewers", "An iron grate opens downward into foul dark water.", prov="cartobot_observed", src="cartobot #90629 pit drop")
    reg(
        90691,
        "Lower Sewer Drop",
        "Rock Tunnel Sewers",
        "Slick walls trap echoes where magic cannot pull you home.",
        prov="cartobot_observed",
        src="cartobot #90691 norecall drop",
        is_dark=True,
        is_norecall=True,
    )
    _rat_tpl = {"name": "a mischievous rat", "keywords": ["rat", "mischievous"], "level": 16, "hp": 140, "hp_max": 140, "avg_dmg": 12, "max_dmg": 18, "xp_value": 2400}
    _slime_tpl = {"name": "a slime creature", "keywords": ["slime", "creature"], "level": 18, "hp": 180, "hp_max": 180, "avg_dmg": 14, "max_dmg": 20, "xp_value": 2800}
    _rat_king_tpl = {"name": "The Rat King", "keywords": ["king", "rat king"], "level": 20, "hp": 320, "hp_max": 320, "avg_dmg": 18, "max_dmg": 26, "xp_value": 4500, "is_boss": True, "loot_items": ["rat king's ring"], "gold_coins": 90}
    reg(90692, "Foul Sewer Tunnel", "Rock Tunnel Sewers", "Sickening green slime coats every brick.", prov="cartobot_observed", src="cartobot mischievous rat & slime creature", is_dark=True, mobs=[SimMob(**_slime_tpl), SimMob(**_rat_tpl)], respawn=[_slime_tpl, _rat_tpl])
    reg(90695, "Rat King's Den", "Rock Tunnel Sewers", "Piles of gnawed bones surround a chittering throne.", prov="help_documented", src="egg.txt CLEANSE THE SEWERS", is_dark=True, mobs=[SimMob(**_rat_king_tpl)], respawn=[_rat_king_tpl])

    _connect_bidir(rms, 80000, "down", 90629, "up")
    rms[90629].exits["down"] = SimExit("down", 90691)
    rms[90691].exits["north"] = SimExit("north", 90692)
    _connect_bidir(rms, 90692, "east", 90695, "west")
    _connect_bidir(rms, 90692, "up", 90629, "down")

    # ---- Mainland Progression Zones (Lv 10 .. 100 + Dualclass Altar) ----
    # Clearly marked provenance='inferred_from_help_range' where exact room logs are absent
    mainland_chain = [
        (21000, "Serran's Outpost", "Lost Civilization", 10, "a lizardman warrior", ["lizardman", "warrior"], 2500, "egg.txt ASSIST SERRAN (Lv11-15)"),
        (22000, "Pentad Courtyard", "Towers Pentad", 18, "Kaekor, Dark Magus", ["kaekor", "magus"], 4500, "egg.txt FIND AND SLAY KAEKOR (Lv18)"),
        (23000, "Mistwood Glade", "Village of Mistwood", 25, "a mistwood stalker", ["stalker", "mistwood"], 7500, "egg.txt VILLAGE OF MISTWOOD Chronicle (Lv20-30)"),
        (24000, "Arravale Ramparts", "Arravale", 35, "an arravale sentry", ["sentry", "arravale"], 12000, "egg.txt ARRAVALE Chronicle (Lv30-40)"),
        (25000, "Dunes of Ember", "Sands of Fire", 50, "a desert fire elemental", ["elemental", "fire"], 18000, "egg.txt SANDS OF FIRE Chronicle (Lv45-55)"),
        (26000, "Cloud Plaza", "Cloud City of Ouranos", 60, "a cloud sentinel", ["sentinel", "cloud"], 24000, "cartobot #16928 up->Ouranos & egg.txt OURANOS"),
        (27000, "Draywin Thicket", "Misty Grove of Draywin", 75, "a grove wyrm", ["wyrm", "grove"], 34000, "egg.txt MISTY GROVE OF DRAYWIN Chronicle (Lv70-80)"),
        (28000, "Citadel Battlement", "Old Citadel Ruins", 80, "a fallen citadel knight", ["knight", "citadel"], 42000, "egg.txt OLD CITADEL RUINS Chronicle (Lv75-85)"),
        (29000, "Brimstone Gate", "Inferno", 88, "an inferno pit fiend", ["fiend", "pit"], 52000, "egg.txt INFERNO Chronicle (Lv80-95)"),
        (30000, "Shogun Courtyard", "Daikomu", 94, "a rogue shadow shogun", ["shogun", "shadow"], 65000, "egg.txt DAIKOMU Chronicle (Lv85-98)"),
        (31000, "Abyssal Rift", "666 Layers of the Abyss", 98, "an abyssal demon lord", ["demon", "lord"], 80000, "egg.txt 666 LAYERS OF THE ABYSS (Lv95-100)"),
    ]
    prev_vnum = 16928
    for vnum, title, area, mlvl, mname, mkws, mxp, src_ref in mainland_chain:
        mtpl = {
            "name": mname,
            "keywords": mkws,
            "level": mlvl,
            "hp": 45 + mlvl * 10,
            "hp_max": 45 + mlvl * 10,
            "avg_dmg": max(4, mlvl // 2),
            "max_dmg": max(8, mlvl),
            "xp_value": mxp,
            "gold_coins": mlvl * 4,
        }
        reg(
            vnum,
            title,
            area,
            f"Paths across {area} test seasoned adventurers.",
            prov="inferred_from_help_range",
            src=src_ref,
            mobs=[SimMob(**mtpl)],
            respawn=[mtpl],
        )
        _connect_bidir(rms, prev_vnum, "north" if prev_vnum == 16928 else "east", vnum, "south" if prev_vnum == 16928 else "west")
        prev_vnum = vnum

    # ---- Temple of Dualclass (#32000) ----
    reg(
        32000,
        "Chamber of Rebirth",
        "Empire of Elandra",
        "Ancient runestones invite Level 100 champions to type 'dualclass now'.",
        prov="help_documented",
        src="egg.txt DUALCLASS & EMPIRE OF ELANDRA",
        is_no_combat=True,
    )
    _connect_bidir(rms, prev_vnum, "up", 32000, "down")
    _connect_bidir(rms, 16928, "up", 26000, "down")

    return w


def seed_world_to_brain(
    brain: Any,
    world: DawnOfDemiseWorld,
    *,
    visited_vnums: tuple[int, ...] = (1730,),
    discover_area_hubs: bool = False,
    import_slist: bool = True,
) -> dict[int, str]:
    """Seed known rooms (default ONLY #1730 at Lv1, or requested hubs) cleanly into BotBrain DB."""
    from dod_bot_pkg.egg_importer import import_egg_knowledge
    from dod_bot_pkg.skills import import_slist_capture

    # Ensure offline egg help (including HELP TRAIN & KEEP/DUALCLASS) + slist are indexed
    if not brain.db.get_help_topic_body("train"):
        import_egg_knowledge(brain.db, world_intel=getattr(brain, "world_intel", None))
    if import_slist and not brain.db.get_kv("slist_captured:warrior"):
        import_slist_capture(brain.db)

    vset = set(visited_vnums)
    if discover_area_hubs:
        vset.update(v for v in world.rooms if v != 2)

    room_keys: dict[int, str] = {}
    for vnum, rm in world.rooms.items():
        if vnum == 2 or vnum not in vset:
            continue
        meta = world.room_meta.get(vnum)
        rk = brain.db.upsert_room(
            vnum,
            rm.title,
            rm.area,
            description=rm.description,
            exits_raw=" ".join(sorted(rm.exits.keys())),
            visited=True,
            mobs_seen=[m.name for m in rm.mobs],
        )
        room_keys[vnum] = rk
        if rm.is_no_combat:
            nc = brain.db.get_kv("no_combat_rooms") or {}
            nc[rk] = {"title": rm.title}
            brain.db.set_kv("no_combat_rooms", nc)
        if meta and meta.is_norecall:
            nr = brain.db.get_kv("norecall_rooms") or {}
            nr[rk] = True
            brain.db.set_kv("norecall_rooms", nr)
        if meta and meta.mana_regen_boost:
            brain.db.upsert_regen_room(
                room_key=rk,
                area=rm.area,
                room_title=rm.title,
                resource_type="mana",
                regen_multiplier=2.0,
                source="help_documented",
            )
    for vnum, rk in room_keys.items():
        rm = world.rooms[vnum]
        for d, ex in rm.exits.items():
            to_rk = room_keys.get(ex.to_vnum)
            brain.db.upsert_room_exit(
                rk,
                d,
                to_room_key=to_rk,
                to_vnum=ex.to_vnum if to_rk else None,
                is_closed=ex.is_closed,
                is_locked=ex.is_locked,
                verified=bool(to_rk and not ex.is_closed and not ex.is_locked),
            )
            if ex.is_door or ex.is_locked:
                brain.db.upsert_room_exit(
                    rk,
                    d,
                    to_room_key=to_rk,
                    to_vnum=ex.to_vnum if to_rk else None,
                    is_closed=ex.is_closed,
                    is_locked=ex.is_locked,
                    blocked_reason="locked" if ex.is_locked else ("closed" if ex.is_closed else None),
                    verified=bool(to_rk and not ex.is_closed and not ex.is_locked),
                )

    cur_rm = world.rooms.get(world.current_vnum)
    cur_rk = room_keys.get(world.current_vnum) or (
        f"{world.current_vnum}::{cur_rm.title}::{cur_rm.area}" if cur_rm else "1730::Magical Room::Academy of Hilorex"
    )
    brain.db.update_character_vitals(
        char_name=world.char_name,
        race=world.race,
        class_name=world.class_name,
        level=world.level,
        hp_cur=world.hp,
        hp_max=world.hp_max,
        resource_type="bp" if world.class_name.lower() in ("vampire", "demon") else "mana",
        resource_cur=world.bp if world.class_name.lower() in ("vampire", "demon") else world.mana,
        resource_max=world.bp_max if world.class_name.lower() in ("vampire", "demon") else world.mana_max,
        mv_cur=world.mv,
        mv_max=world.mv_max,
        xp_cur=world.xp,
        xp_needed=world.xp_needed,
        gold=world.gold,
        total_copper=world.total_copper_on_hand(),
        practice_points=world.practices,
        train_points=world.trains,
        alignment=world.alignment,
        position=world.position,
        room_vnum=world.current_vnum,
        room_title=cur_rm.title if cur_rm else "Magical Room",
        room_area=cur_rm.area if cur_rm else "Academy of Hilorex",
        room_key=cur_rk,
        prompt_has_vnum=1,
        prompt_verified=1,
    )
    brain.mapper.current_room_key = cur_rk
    return room_keys
