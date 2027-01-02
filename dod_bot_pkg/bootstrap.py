"""New-character starter bootstrap for Dawn of Demise (Python 3.10+ stdlib only).

Runs automatically before normal planning for level 1-2 characters with no gear
when the live room is on or near the starter corridor:
1. Captures starter guide (`say no` response + `help start`) and extracts facts.
2. Uses Cartobot map priors to plan a path to the semantic starter-chest room,
   but verifies every next direction against the live LOOK exits before moving.
   Never treats a room vnum alone as proof of location or an exit as verified.
3. Chest: `look in chest`, take 1 of each (max 3 keyword attempts), wear/wield,
   verify with `equipment`, queue for `identify`, record class restrictions.
4. Smithy: ignore Gurg greeting, send `say I need a weapon` once, verify success
   strictly by inventory delta (not fixed wording), retry max 2 times >= 30s apart,
   wield & verify via `equipment`, link weapon type to weapon skill ONLY if
   confirmed in `help`, and persist in `starter_weapons`.
5. Recall: record command selecting `"1 -- Hilorex"` when offered.
6. Practice unlocked skills, mark `bootstrap_done`, and write `docs/bootstrap_report.txt`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import STANDARD_DIRS, find_shortest_path
from dod_bot_pkg.parser import strip_ansi

logger = logging.getLogger("dod_bootstrap")

ORDERED_BOOTSTRAP_STEPS: tuple[str, ...] = (
    "starter_guide",
    "route_to_chest",
    "starter_chest",
    "move_to_smithy",
    "starter_smithy",
    "set_recall",
    "practice_skills",
    "finalize",
)

WEAPON_TYPE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("dagger", ("dagger", "dirk", "stiletto", "knife", "kris")),
    ("mace", ("mace", "morningstar", "scepter")),
    ("hammer", ("hammer", "maul", "warhammer")),
    ("club", ("club", "cudgel")),
    ("flail", ("flail",)),
    ("sword", ("sword", "blade", "scimitar", "longsword", "shortsword", "rapier", "claymore")),
    ("axe", ("axe", "hatchet", "cleaver", "battleaxe")),
    ("spear", ("spear", "pike", "lance", "javelin")),
    ("staff", ("staff", "quarterstaff", "rod")),
    ("whip", ("whip", "lash")),
    ("bow", ("bow", "crossbow")),
)

WEAPON_TYPE_TO_HELP_SKILL_CANDIDATES: dict[str, tuple[str, ...]] = {
    "dagger": ("pierce", "dagger", "daggers", "stab"),
    "mace": ("bludgeon", "mace", "maces"),
    "hammer": ("bludgeon", "hammer", "hammers"),
    "club": ("bludgeon", "club"),
    "flail": ("bludgeon", "flail"),
    "sword": ("slash", "sword", "swords", "long blades"),
    "axe": ("slash", "axe", "axes"),
    "spear": ("pierce", "spear", "spears"),
    "staff": ("bludgeon", "staff", "staves"),
    "whip": ("whip", "whips"),
    "bow": ("archery", "bow", "bows"),
}


def parse_help_start_facts(text: str) -> dict[str, Any]:
    """Extract verified starter facts and mob level pairs from `help start` output."""
    plain = strip_ansi(text or "")
    low = plain.lower()
    facts: dict[str, Any] = {
        "smithy_phrase": "say I need a weapon" if ("need a weapon" in low or "blacksmith" in low or "smithy" in low) else None,
        "avatar_action": "bow" if ("bow" in low and "hilorex" in low) else None,
        "food_phrase": "say I need food" if ("need food" in low) else None,
        "mana_regen_room": (
            "Magical Room southwest of Hilorex"
            if ("magical room" in low or "southwest of hilorex" in low)
            else None
        ),
        "starter_quest": "slay Yigos" if "yigos" in low else None,
        "mob_levels": {},
    }
    mob_levels: dict[str, int] = {}
    for m in re.finditer(r"([A-Za-z'][A-Za-z0-9' -]{1,28}):\s*(\d+)", plain):
        k = m.group(1).strip()
        if k.lower() in ("exits", "room", "note", "notes", "tip", "syntax"):
            continue
        mob_levels[k] = int(m.group(2))
    facts["mob_levels"] = mob_levels
    return facts


def detect_weapon_type(weapon_name: str, extra_text: str = "") -> Optional[str]:
    hay = f"{strip_ansi(weapon_name)} {strip_ansi(extra_text)}".lower()
    for wtype, kws in WEAPON_TYPE_KEYWORDS:
        for kw in kws:
            if re.search(rf"\b{re.escape(kw)}\b", hay):
                return wtype
    return None


# Verified starter-corridor fallback steps from Cartobot's Hobgoblin Keep map.
# Direction hints never authorize movement: the current LOOK must advertise the
# exit, and the resulting room must match the expected vnum, title, and area.
ACADEMY_APPROACH_STEPS: dict[int, tuple[str, str, int, str]] = {
    1713: ("hidden tunnel", "down", 1716, "underground hideout"),
    1715: ("newbie message board room", "north", 1716, "underground hideout"),
    1716: ("underground hideout", "northeast", 1731, "plain underground room"),
    1717: ("the reading room", "up", 1716, "underground hideout"),
    1729: ("training room", "east", 1716, "underground hideout"),
}

class BootstrapManager:
    """Resumable SQLite-checkpointed starter bootstrap pipeline."""

    ORDERED_STEPS = ORDERED_BOOTSTRAP_STEPS

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        mapper: Any,
        equipment: Any,
        skills: Any,
        survival: Any,
        *,
        login: Optional[Any] = None,
        bosses: Optional[Any] = None,
        quests: Optional[Any] = None,
        config: Optional[BotConfig] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
        step_timeout_sec: Optional[float] = None,
        report_path: Optional[str] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.mapper = mapper
        self.equipment = equipment
        self.skills = skills
        self.survival = survival
        self.login = login
        self.bosses = bosses
        self.quests = quests
        self.config = config
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._clock = clock or time.monotonic
        self._sleep = sleep_fn or asyncio.sleep
        self.step_timeout_sec = float(
            step_timeout_sec
            if step_timeout_sec is not None
            else (config.bootstrap_step_timeout_sec if config else 45.0)
        )
        self.report_path = report_path or (
            config.bootstrap_report_path if config else "docs/bootstrap_report.txt"
        )
        self.step_active: bool = False
        self.active_step: Optional[str] = None

    def _has_baseline_gear(self, player_state: Optional[dict[str, Any]] = None) -> bool:
        if self.equipment is not None and hasattr(self.equipment, "assess_gear_coverage"):
            cov = self.equipment.assess_gear_coverage(player_state)
            return bool(cov.get("gear_satisfied"))
        gear = self.db.get_equipped_gear()
        slots = {str(g.get("slot") or "").lower() for g in gear}
        has_w = bool(slots & {"wield", "wielded", "main_hand", "weapon", "dual_wield"})
        armor_cnt = sum(1 for g in gear if str(g.get("slot") or "").lower() not in {"wield", "wielded", "main_hand", "weapon", "dual_wield", "light"})
        return has_w and armor_cnt >= 2

    def _starter_chest_room_keys(self) -> list[str]:
        """Return semantic starter-chest targets from live rooms and Cartobot priors."""
        keys: list[str] = []
        try:
            rows = self.db.conn.execute(
                """
                SELECT room_key FROM rooms
                WHERE LOWER(COALESCE(title, '')) LIKE '%plain underground room%'
                   OR LOWER(COALESCE(title, '')) LIKE '%before the smithy%'
                """
            ).fetchall()
            keys.extend(str(row["room_key"]) for row in rows if row["room_key"])
        except Exception:
            pass
        try:
            rows = self.db.conn.execute(
                """
                SELECT vnum, name, area FROM cartobot_rooms
                WHERE LOWER(COALESCE(name, '')) LIKE '%plain underground room%'
                   OR LOWER(COALESCE(name, '')) LIKE '%before the smithy%'
                """
            ).fetchall()
            keys.extend(
                f"{int(row['vnum'])}::{str(row['name']).strip()}::{str(row['area']).strip()}"
                for row in rows
                if row["vnum"] is not None and row["name"] and row["area"]
            )
        except Exception:
            pass
        return list(dict.fromkeys(keys))

    def _path_to_starter_chest(
        self,
        start_room_key: Optional[str],
        *,
        max_hops: int = 6,
    ) -> Optional[list[tuple[str, str]]]:
        """Find a safe route to the starter chest, allowing Cartobot edges only as unverified priors.

        Callers must verify each next direction against the current live LOOK exits
        before moving. Cartobot data chooses a candidate corridor; it never grants
        permission to walk an unobserved exit.
        """
        if not start_room_key:
            return None
        state = self.db.get_character_state()
        level = int(state["level"]) if state.get("level") is not None else None
        best: Optional[list[tuple[str, str]]] = None
        for target_key in self._starter_chest_room_keys():
            try:
                path = find_shortest_path(
                    self.db,
                    str(start_room_key),
                    target_key,
                    avoid_dangerous=True,
                    char_level=level,
                    allow_cartobot=True,
                    include_unverified=True,
                )
            except Exception:
                continue
            if path is None or len(path) > max(0, int(max_hops)):
                continue
            if best is None or len(path) < len(best):
                best = list(path)
        return best

    def _verified_fallback_step(
        self, title: str, live_exits: set[str]
    ) -> Optional[tuple[str, int, str]]:
        """Use a narrow Cartobot fallback only in a uniquely identified Keep corridor room."""
        state = self.db.get_character_state()
        if str(state.get("room_area") or "").strip().lower() != "hobgoblin keep":
            return None
        vnum = state.get("room_vnum")
        if vnum is None:
            return None
        title_low = str(title or "").strip().lower()
        if int(vnum) == 1732 and self.is_smithy_room_match(title, title, set()):
            candidate = ("southwest", 1731, "plain underground room")
        else:
            known = ACADEMY_APPROACH_STEPS.get(int(vnum))
            if not known or known[0] not in title_low:
                return None
            candidate = (known[1], known[2], known[3])
        direction = STANDARD_DIRS.get(candidate[0].strip().lower(), candidate[0].strip().lower())
        if direction not in self._normalize_exits(live_exits):
            return None
        return direction, candidate[1], candidate[2]

    def is_in_or_near_hilorex(self, player_state: Optional[dict[str, Any]] = None) -> bool:
        """Return True for Hilorex by semantic room identity or a short mapped path to its starter chest.

        Room vnums alone are not identity. The Hobgoblin Keep starter corridor,
        for example, starts at Training Room (#1729), continues east to the
        Underground Hideout (#1716), then northeast to the chest (#1731).
        """
        st = player_state or self.db.get_character_state()
        r_key, title, text, exits = self._current_room_info()
        area_low = str(st.get("room_area") or "").strip().lower()
        if "hilorex" in area_low:
            return True
        if (
            self.is_magical_room_match(title, text)
            or self.is_hilorex_room_match(title, text)
            or self.is_chest_room_match(title, text, exits)
            or self.is_smithy_room_match(title, text, exits)
        ):
            return True
        if r_key and self._path_to_starter_chest(r_key, max_hops=4) is not None:
            return True
        if r_key:
            rows = self.db.conn.execute(
                """
                SELECT room_key FROM rooms
                WHERE LOWER(COALESCE(area, '')) LIKE '%hilorex%'
                   OR LOWER(COALESCE(title, '')) LIKE '%hilorex%'
                """
            ).fetchall()
            for r in rows:
                t_key = str(r["room_key"])
                if t_key == r_key:
                    return True
                if find_shortest_path(self.db, r_key, t_key, avoid_dangerous=True):
                    return True
        return False

    def can_acquire_hilorex_gear(self, player_state: Optional[dict[str, Any]] = None) -> bool:
        """True if Lv<=2 character is missing weapon/armor and is inside or reachable to Hilorex."""
        if bool(self.db.get_kv("bootstrap_done")):
            return False
        st = player_state or self.db.get_character_state()
        lvl = st.get("level")
        if lvl is not None and int(lvl) > 2:
            return False
        if self._has_baseline_gear(st):
            return False
        return self.is_in_or_near_hilorex(st)

    def should_run(self, player_state: Optional[dict[str, Any]] = None) -> bool:
        # Validate a persisted "done" marker before honoring it. Older runs could
        # mark bootstrap complete even though the weapon was never actually wielded.
        if bool(self.db.get_kv("bootstrap_done")):
            pending = self.next_pending_step()
            if pending is None:
                return False
            self.db.set_kv("bootstrap_done", False)

        fin_row = self.db.get_bootstrap_step("finalize")
        if (
            fin_row
            and str(fin_row.get("status") or "").lower() == "blocked"
            and self.next_pending_step() is None
        ):
            return False

        st = player_state or self.db.get_character_state()
        if bool(st.get("in_combat")):
            return False
        lvl = st.get("level")
        if lvl is not None and int(lvl) > 2:
            return False
        if not self.is_in_or_near_hilorex(st):
            return False

        if self._has_baseline_gear(st):
            if bool(self.db.get_kv("bootstrap_started")):
                next_s = self.next_pending_step()
                if next_s in ("set_recall", "practice_skills", "finalize"):
                    return True
            return False

        # A partially equipped novice still needs the chest/weapon bootstrap.
        # Requiring an entirely empty equipment table silently skipped characters
        # who spawned with clothes or one starter armor item but no weapon.
        return True

    def is_fresh_character(self, player_state: Optional[dict[str, Any]] = None) -> bool:
        if bool(self.db.get_kv("bootstrap_done")):
            return False
        st = player_state or self.db.get_character_state()
        lvl = int(st.get("level") or 1)
        return lvl <= 2 and len(self.db.get_equipped_gear()) == 0

    def heal_false_bootstrap_steps(self) -> list[str]:
        """Reset false-positive smithy/chest bootstrap steps recorded while still in 'before the Smithy'."""
        healed: list[str] = []
        move_row = self.db.get_bootstrap_step("move_to_smithy")
        smithy_row = self.db.get_bootstrap_step("starter_smithy")
        chest_row = self.db.get_bootstrap_step("starter_chest")

        if move_row and str(move_row.get("status") or "").lower() == "done":
            hay = " ".join(
                str(move_row.get(k) or "")
                for k in ("reason", "reply_text", "detail_json")
            ).lower()
            if (
                "before the smithy" in hay
                or "plain underground room" in hay
            ) and ("hilorex's smithy" not in hay and "cyclopean blacksmith" not in hay and "gurg" not in hay):
                self.db.conn.execute(
                    "DELETE FROM bootstrap_steps WHERE step_name IN ('move_to_smithy', 'starter_smithy')"
                )
                self.db.conn.commit()
                self.db.set_kv("bootstrap_done", False)
                healed.extend(["move_to_smithy", "starter_smithy"])

        if chest_row and str(chest_row.get("status") or "").lower() == "done":
            detail = {}
            try:
                detail = json.loads(chest_row.get("detail_json") or "{}")
            except Exception:
                detail = {}
            taken_cnt = int(detail.get("taken_count") or 0)
            listed_cnt = int(detail.get("listed_count") or 0)
            reply_low = str(chest_row.get("reply_text") or "").lower()
            reason_low = str(chest_row.get("reason") or "").lower()
            if (
                taken_cnt == 0
                and listed_cnt == 0
                and ("closed" in reply_low or "taken=0/0" in reason_low)
                and not self._has_baseline_gear()
                and not bool(self.db.get_kv("starter_chest_empty_verified"))
            ):
                self.db.conn.execute("DELETE FROM bootstrap_steps WHERE step_name = 'starter_chest'")
                self.db.conn.commit()
                self.db.set_kv("bootstrap_done", False)
                healed.append("starter_chest")

        if smithy_row and str(smithy_row.get("status") or "").lower() == "failed" and "move_to_smithy" in healed:
            self.db.set_kv("bootstrap_done", False)
        return healed

    def _finalize_prereqs_ok(self) -> tuple[bool, list[str]]:
        """Check whether all critical bootstrap prerequisites actually succeeded."""
        reasons: list[str] = []
        steps_by_name = {r["step_name"]: r for r in self.db.get_bootstrap_steps()}
        equipped = self.db.get_equipped_gear()
        has_wield = any(str(g.get("slot") or "").lower() == "wield" for g in equipped)
        has_chest_or_gear = self._has_baseline_gear() or bool(self.db.get_kv("starter_chest_empty_verified"))

        for sname in self.ORDERED_STEPS[:-1]:
            row = steps_by_name.get(sname)
            if row is None:
                reasons.append(f"{sname}:missing")
                continue
            st_val = str(row.get("status") or "").lower()
            if st_val == "failed":
                reasons.append(f"{sname}:failed:{row.get('reason') or ''}".rstrip(":"))
            elif st_val == "skipped":
                if sname in ("route_to_chest", "starter_chest") and not has_chest_or_gear:
                    reasons.append(f"{sname}:skipped_without_gear")
                elif sname in ("move_to_smithy", "starter_smithy") and not has_wield:
                    reasons.append(f"{sname}:skipped_without_weapon")
            elif st_val != "done":
                reasons.append(f"{sname}:incomplete:{st_val}")

        if not has_wield:
            reasons.append("weapon_not_wielded")
        smithy_row = steps_by_name.get("starter_smithy")
        if smithy_row and str(smithy_row.get("status") or "").lower() == "done":
            try:
                det = json.loads(smithy_row.get("detail_json") or "{}")
            except Exception:
                det = {}
            if not det.get("wielded"):
                reasons.append("starter_smithy_not_wielded")

        return len(reasons) == 0, reasons

    def _reopen_route_if_moved(self, has_chest_or_gear: bool) -> None:
        """Retry a failed chest route only after the character leaves its failure room."""
        if has_chest_or_gear:
            return
        row = self.db.get_bootstrap_step("route_to_chest")
        if not row or str(row.get("status") or "").lower() != "failed":
            return
        room_key = self.db.get_character_state().get("room_key")
        failed_room = self.db.get_kv("bootstrap_route_failed_room")
        if not room_key or not failed_room or room_key == failed_room:
            return
        self.db.conn.execute(
            "DELETE FROM bootstrap_steps WHERE step_name IN "
            "('route_to_chest', 'starter_chest', 'move_to_smithy', 'starter_smithy', 'finalize')"
        )
        self.db.conn.commit()
        self.db.set_kv("bootstrap_done", False)

    def next_pending_step(self) -> Optional[str]:
        self.heal_false_bootstrap_steps()
        fin_row = self.db.get_bootstrap_step("finalize")
        if fin_row and str(fin_row.get("status") or "").lower() == "done":
            ok_pre, _ = self._finalize_prereqs_ok()
            if not ok_pre:
                self.db.conn.execute("DELETE FROM bootstrap_steps WHERE step_name = 'finalize'")
                self.db.conn.commit()
                self.db.set_kv("bootstrap_done", False)

        has_wield = any(str(g.get("slot") or "").lower() == "wield" for g in self.db.get_equipped_gear())
        has_chest_or_gear = self._has_baseline_gear() or bool(self.db.get_kv("starter_chest_empty_verified"))
        self._reopen_route_if_moved(has_chest_or_gear)

        for name in self.ORDERED_STEPS:
            row = self.db.get_bootstrap_step(name)
            if row is None:
                return name
            st_val = str(row.get("status") or "").lower()
            if name == "finalize":
                if st_val not in ("done", "blocked"):
                    return name
                continue
            if st_val == "done":
                continue
            if st_val == "skipped":
                if name in ("starter_guide", "set_recall", "practice_skills"):
                    continue
                if name == "starter_chest":
                    route_row = self.db.get_bootstrap_step("route_to_chest")
                    route_status = str((route_row or {}).get("status") or "").lower()
                    if has_chest_or_gear or route_status in ("failed", "blocked"):
                        # A chest skipped because its prerequisite route failed is terminal.
                        # Retrying it from the same non-chest room creates a permanent
                        # bootstrap loop that starves ordinary progression.
                        continue
                if name == "route_to_chest" and has_chest_or_gear:
                    continue
                if name in ("move_to_smithy", "starter_smithy") and has_wield:
                    continue
                # A skipped step is terminal until its explicit recovery condition is met.
                continue
            if st_val == "failed":
                # Allow finalize to record blocked status rather than returning None on unmet failures
                continue
            return name
        return None

    # ------------------------------------------------------------------
    # Room Text/Exit Validators (NEVER identify Chest/Smithy by vnum alone)
    # ------------------------------------------------------------------
    @staticmethod
    def _room_context_from_db_and_lines(
        db_room: Optional[dict[str, Any]],
        extra_lines: Optional[list[str]] = None,
    ) -> tuple[str, str, set[str]]:
        title = str((db_room or {}).get("title") or "")
        desc = str((db_room or {}).get("description") or "")
        lines_txt = "\n".join(strip_ansi(l) for l in (extra_lines or []))
        combined_text = f"{title}\n{desc}\n{lines_txt}".strip()
        exits: set[str] = set()
        if db_room and db_room.get("room_key"):
            # Read exits via caller if available
            pass
        return title, combined_text, exits

    def _current_room_info(
        self, extra_lines: Optional[list[str]] = None
    ) -> tuple[Optional[str], str, str, set[str]]:
        st = self.db.get_character_state()
        r_key = st.get("room_key")
        db_room = self.db.get_room(r_key) if r_key else None
        title = str((db_room or {}).get("title") or st.get("room_title") or "")
        desc = str((db_room or {}).get("description") or "")
        lines_txt = "\n".join(strip_ansi(l).strip() for l in (extra_lines or []) if strip_ansi(l).strip())
        combined = "\n".join(p for p in (title, desc, lines_txt) if p)

        exits: set[str] = set()
        if r_key:
            for ex in self.db.get_room_exits(r_key):
                # Stored movement permissions must be confirmed edges with a known destination.
                if not bool(ex.get("verified")) or not ex.get("to_room_key"):
                    continue
                raw_d = str(ex["direction"]).strip().lower()
                if raw_d:
                    exits.add(STANDARD_DIRS.get(raw_d, raw_d))
        for l in extra_lines or []:
            plain = strip_ansi(l).strip()
            m_ex = re.search(r"Exits:\s*([^\]]+)", plain, re.IGNORECASE)
            if m_ex:
                for tok in re.split(r"[\s,]+", m_ex.group(1).strip()):
                    t_low = tok.strip(".").lower()
                    if t_low and t_low != "none":
                        exits.add(STANDARD_DIRS.get(t_low, t_low))
        return r_key, title, combined, exits

    @staticmethod
    def _live_exits_from_lines(lines: Optional[list[str]]) -> set[str]:
        """Return only exits explicitly advertised by the current live room response."""
        exits: set[str] = set()
        for line in lines or []:
            plain = strip_ansi(line).strip()
            match = re.search(r"Exits:\s*([^\]]+)", plain, re.IGNORECASE)
            if not match:
                continue
            for token in re.split(r"[\s,]+", match.group(1).strip()):
                direction = token.strip(".").lower()
                if direction and direction != "none":
                    exits.add(STANDARD_DIRS.get(direction, direction))
        return exits

    @staticmethod
    def _normalize_exits(exits: set[str]) -> set[str]:
        return {STANDARD_DIRS.get(str(e).strip().lower(), str(e).strip().lower()) for e in exits if str(e).strip()}

    @staticmethod
    def is_chest_room_match(title: str, text: str, exits: set[str]) -> bool:
        t_low = title.lower()
        txt_low = text.lower()
        norm_exits = BootstrapManager._normalize_exits(exits)
        title_or_text_ok = (
            "plain underground room" in t_low
            or "before the smithy" in t_low
            or (
                ("chest" in txt_low or "small iron chest" in txt_low or "armor lies open" in txt_low)
                and ("smoke" in txt_low or "smithy" in txt_low or "lies open" in txt_low)
            )
        )
        exits_ok = (not norm_exits) or ({"northeast", "southwest"} <= norm_exits)
        return bool(title_or_text_ok and exits_ok)

    @staticmethod
    def is_smithy_room_match(title: str, text: str, exits: set[str]) -> bool:
        t_low = title.lower()
        txt_low = text.lower()
        norm_exits = BootstrapManager._normalize_exits(exits)
        # Never treat the pre-smithy chest room ("Plain Underground Room, before the Smithy") as the smithy
        if (
            ("before the smithy" in t_low or "plain underground room" in t_low or "before the smithy" in txt_low)
            and ("hilorex's smithy" not in t_low and "cyclopean blacksmith" not in txt_low and "gurg" not in txt_low)
        ):
            return False
        title_or_text_ok = (
            "hilorex's smithy" in t_low
            or ("smithy" in t_low and "before" not in t_low)
            or "cyclopean blacksmith" in txt_low
            or "gurg" in txt_low
        )
        exits_ok = (not norm_exits) or ("southwest" in norm_exits)
        return bool(title_or_text_ok and exits_ok)

    @staticmethod
    def is_hilorex_room_match(title: str, text: str) -> bool:
        hay = f"{title}\n{text}".lower()
        return ("hilorex" in hay or "avatar" in hay) and "smithy" not in hay

    @staticmethod
    def is_magical_room_match(title: str, text: str) -> bool:
        hay = f"{title}\n{text}".lower()
        return "magical room" in hay or ("magical" in hay and "mana" in hay)

    async def _move_and_capture(
        self, direction: str, expected_to_key: Optional[str] = None
    ) -> tuple[bool, list[str]]:
        """Move one step and capture the room reached; mapped routes carry exact destination identity."""
        if self.mapper is not None and hasattr(self.mapper, "step_move"):
            ok, room_key = await self.mapper.step_move(
                direction, expected_to_key=expected_to_key
            )
            room = self.db.get_room(room_key) if isinstance(room_key, str) and room_key else (room_key if isinstance(room_key, dict) else None)
            lines: list[str] = []
            if room:
                parts: list[str] = [str(room.get("title") or ""), str(room.get("description") or "")]
                if room.get("raw_ansi_look"):
                    parts.extend(strip_ansi(str(room["raw_ansi_look"])).splitlines())
                lines = [p for p in parts if p]
            # Try look only if lines are empty and room had no description
            if ok and not lines:
                try:
                    lres = await self.gate.send("look", cooldown_key=f"bootstrap:look:{direction}", respect_cooldown=False)
                    lines = [strip_ansi(l) for l in (lres.lines or [])]
                except FailedActionError:
                    pass
            return bool(ok), lines
        try:
            res = await self.gate.send(direction, cooldown_key=f"bootstrap:move:{direction}", respect_cooldown=False)
            return res.outcome == "ok", [strip_ansi(l) for l in (res.lines or [])]
        except FailedActionError as exc:
            return False, [str(exc)]

    async def _look_room_lines(self) -> list[str]:
        st = self.db.get_character_state()
        if self.mapper is not None and hasattr(self.mapper, "sync_current_room"):
            area_hint = str(st.get("room_area") or "").strip()
            if not area_hint or area_hint.lower() == "unknown area":
                try:
                    vnum = int(st.get("room_vnum")) if st.get("room_vnum") is not None else None
                    area_row = self.db.conn.execute(
                        "SELECT area FROM cartobot_rooms WHERE vnum = ? LIMIT 1",
                        (vnum,),
                    ).fetchone() if vnum is not None else None
                    area_hint = str(area_row["area"] or "").strip() if area_row else ""
                except Exception:
                    area_hint = ""
            area_hint = area_hint or "Unknown Area"
            try:
                synced_key = await self.mapper.sync_current_room(current_area=str(area_hint))
                if synced_key:
                    # Trust only the response captured by this sync call. Never
                    # reconstruct "live" exits from persisted room.exits_raw.
                    captured_look = getattr(self.mapper, "last_look_lines", None)
                    if captured_look is not None:
                        return [
                            strip_ansi(line).strip()
                            for line in captured_look
                            if strip_ansi(line).strip()
                        ]
                    row = self.db.get_room(synced_key)
                    if row and row.get("raw_ansi_look"):
                        lines = [
                            strip_ansi(l).strip()
                            for l in str(row["raw_ansi_look"]).splitlines()
                            if strip_ansi(l).strip()
                        ]
                        if lines:
                            return lines
                    if row:
                        built = [str(row.get("title") or "").strip(), str(row.get("description") or "").strip()]
                        if row.get("exits_raw"):
                            built.append(f"Exits: {row['exits_raw']}")
                        lines = [b for b in built if b]
                        if lines:
                            return lines
            except Exception:
                pass
        try:
            res = await self.gate.send("look", cooldown_key="bootstrap:look", respect_cooldown=False)
            lines = [strip_ansi(l).strip() for l in (res.lines or []) if strip_ansi(l).strip()]
            if self.mapper is not None and hasattr(self.mapper, "parse_look_block") and lines:
                self.mapper.parse_look_block(lines)
            return lines
        except FailedActionError:
            return []

    def _effective_step_timeout(self, step: str) -> float:
        if step == "starter_chest" and self.step_timeout_sec >= 10.0:
            # Taking and wearing the full starter set can exceed the default 45s.
            return max(self.step_timeout_sec, 180.0)
        if step == "starter_smithy" and self.step_timeout_sec >= 10.0:
            # Gurg allows up to 2 retries >= 30s apart (>60s elapsed).
            return max(self.step_timeout_sec, 100.0)
        return self.step_timeout_sec

    # ------------------------------------------------------------------
    # Main Step Runner (with SQLite Resume & Per-Step Timeout)
    # ------------------------------------------------------------------
    async def run_next_step(self) -> dict[str, Any]:
        self.db.set_kv("bootstrap_started", True)
        step = self.next_pending_step()
        if step is None:
            return await self._step_finalize()

        self.step_active = True
        self.active_step = step
        eff_timeout = self._effective_step_timeout(step)
        try:
            coro = self._dispatch_step(step)
            result = await asyncio.wait_for(coro, timeout=eff_timeout)
            if step == "route_to_chest" and result.get("status") == "failed":
                self.db.set_kv(
                    "bootstrap_route_failed_room", self.db.get_character_state().get("room_key")
                )
            return result
        except asyncio.TimeoutError:
            reason = f"step_timeout:{eff_timeout}s"
            self.db.upsert_bootstrap_step(step, "failed", reason=reason)
            logger.warning("Bootstrap step '%s' failed (%s); moving on.", step, reason)
            return {"step": step, "status": "failed", "reason": reason}
        except Exception as exc:
            reason = f"step_exception:{exc}"
            self.db.upsert_bootstrap_step(step, "failed", reason=reason)
            logger.warning("Bootstrap step '%s' failed (%s); moving on.", step, reason)
            return {"step": step, "status": "failed", "reason": reason}
        finally:
            self.step_active = False
            self.active_step = None

    async def _dispatch_step(self, step: str) -> dict[str, Any]:
        if step == "starter_guide":
            return await self._step_starter_guide()
        if step == "route_to_chest":
            return await self._step_route_to_chest()
        if step == "starter_chest":
            return await self._step_starter_chest()
        if step == "move_to_smithy":
            return await self._step_move_to_smithy()
        if step == "starter_smithy":
            return await self._step_starter_smithy()
        if step == "set_recall":
            return await self._step_set_recall()
        if step == "practice_skills":
            return await self._step_practice_skills()
        return await self._step_finalize()

    async def _step_starter_guide(self) -> dict[str, Any]:
        replies: list[str] = []
        if (
            self.login is not None
            and getattr(self.login, "hilorex_prompt_seen", False)
            and not self.db.get_starter_guide("say_no")
        ):
            ans = await self.login.answer_hilorex_say_no()
            if ans.get("raw_text"):
                replies.append(str(ans["raw_text"]))

        help_body = self.db.get_help_topic_body("start")
        if help_body is None:
            try:
                res = await self.gate.send("help start", cooldown_key="bootstrap:help:start", respect_cooldown=False)
                if res.outcome == "ok" and res.lines:
                    raw = "\n".join(res.lines)
                    help_body = "\n".join(strip_ansi(l) for l in res.lines)
                    self.db.save_command_capture("help start", raw, help_body)
                    self.db.upsert_help_topic(
                        primary_keyword="START",
                        min_level=0,
                        aliases=["START"],
                        keywords_raw="START",
                        body_raw_ansi=raw,
                        body_plain=help_body,
                    )
            except FailedActionError:
                pass

        facts = parse_help_start_facts(help_body or "")
        if help_body:
            self.db.upsert_starter_guide("help_start", help_body, facts)
            replies.append(help_body[:300])

        # Mark verified magical room fact if present
        if facts.get("mana_regen_room"):
            self.db.set_kv("starter_mana_regen_hint", facts["mana_regen_room"])

        summary = "Captured starter guide & `help start` facts."
        self.db.upsert_bootstrap_step(
            "starter_guide",
            "done",
            reason=summary,
            reply_text="\n".join(replies) if replies else None,
            detail={"facts": facts},
        )
        return {"step": "starter_guide", "status": "done", "summary": summary, "facts": facts}

    async def _step_route_to_chest(self) -> dict[str, Any]:
        lines = await self._look_room_lines()
        if not lines:
            reason = "live_room_look_unavailable_before_route_to_chest"
            self.db.upsert_bootstrap_step("route_to_chest", "failed", reason=reason)
            return {"step": "route_to_chest", "status": "failed", "reason": reason}

        collected_replies: list[str] = ["\n".join(lines)]
        for hop in range(6):
            r_key, title, text, exits = self._current_room_info(lines)
            if self.is_chest_room_match(title, text, exits):
                summary = f"Confirmed route and arrived at chest room '{title}'."
                self.db.upsert_bootstrap_step(
                    "route_to_chest",
                    "done",
                    reason=summary,
                    reply_text="\n".join(collected_replies)[:1000],
                    detail={"room_key": r_key, "title": title, "exits": sorted(exits), "hops": hop},
                )
                return {"step": "route_to_chest", "status": "done", "summary": summary}

            if self.is_magical_room_match(title, text) and r_key:
                self.db.upsert_regen_room(
                    room_key=r_key,
                    area=self.db.get_character_state().get("room_area"),
                    room_title=title,
                    resource_type="mana",
                    regen_multiplier=2.0,
                    source="starter_bootstrap",
                    notes="Magical Room in the Hobgoblin Keep starter corridor",
                )
            if self.is_hilorex_room_match(title, text) and not self.db.get_kv("hilorex_bow_done"):
                try:
                    bres = await self.gate.send("bow", cooldown_key="bootstrap:bow", respect_cooldown=False)
                    b_txt = "\n".join(strip_ansi(l) for l in (bres.lines or []) if strip_ansi(l).strip())
                    if b_txt:
                        collected_replies.append(b_txt)
                    self.db.set_kv("hilorex_bow_done", True)
                except FailedActionError:
                    pass

            if not r_key:
                reason = f"route_to_chest_missing_current_room_key:room='{title}'"
                self.db.upsert_bootstrap_step(
                    "route_to_chest", "failed", reason=reason, reply_text="\n".join(collected_replies)[:1000]
                )
                return {"step": "route_to_chest", "status": "failed", "reason": reason}

            path = self._path_to_starter_chest(r_key, max_hops=6)
            live_exits = self._live_exits_from_lines(lines)
            fallback_identity: Optional[tuple[int, str]] = None
            if path:
                direction, expected_room_key = path[0]
                direction = STANDARD_DIRS.get(str(direction).strip().lower(), str(direction).strip().lower())
            else:
                fallback = self._verified_fallback_step(title, live_exits)
                if fallback is None:
                    reason = f"no_safe_mapped_or_live_verified_fallback_to_starter_chest_from:'{title}'"
                    self.db.upsert_bootstrap_step(
                        "route_to_chest", "failed", reason=reason, reply_text="\n".join(collected_replies)[:1000]
                    )
                    return {"step": "route_to_chest", "status": "failed", "reason": reason}
                direction, fallback_vnum, fallback_title = fallback
                expected_room_key = None
                fallback_identity = (fallback_vnum, fallback_title)
            if direction not in live_exits:
                reason = (
                    f"mapped_route_exit_not_live_verified:from='{title}' direction='{direction}' "
                    f"(live_exits={sorted(live_exits)})"
                )
                self.db.upsert_bootstrap_step(
                    "route_to_chest", "failed", reason=reason, reply_text="\n".join(collected_replies)[:1000]
                )
                return {"step": "route_to_chest", "status": "failed", "reason": reason}

            ok_move, move_lines = await self._move_and_capture(
                direction, expected_to_key=expected_room_key
            )
            if move_lines:
                collected_replies.append("\n".join(move_lines))
            if not ok_move:
                reason = f"mapped_route_move_failed:direction='{direction}' from='{title}'"
                self.db.upsert_bootstrap_step(
                    "route_to_chest", "failed", reason=reason, reply_text="\n".join(collected_replies)[:1000]
                )
                return {"step": "route_to_chest", "status": "failed", "reason": reason}

            expected_vnum: Optional[int] = None
            expected_title: Optional[str] = None
            if expected_room_key:
                try:
                    expected_vnum = int(str(expected_room_key).split("::", 1)[0])
                except (TypeError, ValueError):
                    pass
            elif fallback_identity:
                expected_vnum, expected_title = fallback_identity
            actual_state = self.db.get_character_state()
            actual_vnum = actual_state.get("room_vnum")
            actual_room_key = str(actual_state.get("room_key") or "")
            actual_room = self.db.get_room(actual_room_key) if actual_room_key else None
            if expected_room_key:
                expected_room = self.db.get_room(expected_room_key)
                identity_ok = bool(
                    actual_room_key
                    and actual_room_key == expected_room_key
                    and expected_room
                    and actual_room
                    and str(actual_room.get("title") or "") == str(expected_room.get("title") or "")
                    and str(actual_room.get("area") or "").strip().lower()
                        == str(expected_room.get("area") or "").strip().lower()
                )
            else:
                actual_title = str((actual_room or {}).get("title") or actual_state.get("room_title") or "").lower()
                actual_area = str((actual_room or {}).get("area") or actual_state.get("room_area") or "").strip().lower()
                live_area = actual_area
                if self.mapper is not None and hasattr(self.mapper, "_resolve_area_via_where"):
                    try:
                        live_area = await self.mapper._resolve_area_via_where("Unknown Area")
                    except Exception:
                        live_area = "Unknown Area"
                identity_ok = bool(
                    fallback_identity
                    and actual_room_key
                    and actual_room
                    and expected_vnum is not None
                    and actual_vnum is not None
                    and int(actual_vnum) == expected_vnum
                    and expected_title
                    and expected_title in actual_title
                    and live_area.strip().lower() == "hobgoblin keep"
                )
            if (
                not identity_ok
                or (expected_vnum is not None and (actual_vnum is None or int(actual_vnum) != expected_vnum))
            ):
                reason = (
                    f"mapped_route_room_identity_unverified:direction='{direction}' "
                    f"expected_room_key='{expected_room_key}' actual_room_key='{actual_room_key}' "
                    f"expected_vnum={expected_vnum} actual_vnum={actual_vnum} "
                    f"expected_title='{expected_title or ''}' "
                    f"actual_title='{(actual_room or {}).get('title') or actual_state.get('room_title') or ''}' "
                    f"actual_area='{(actual_room or {}).get('area') or actual_state.get('room_area') or ''}'"
                )
                self.db.upsert_bootstrap_step(
                    "route_to_chest", "failed", reason=reason, reply_text="\n".join(collected_replies)[:1000]
                )
                return {"step": "route_to_chest", "status": "failed", "reason": reason}

            has_live_exits = any(re.search(r"\bExits\s*:", strip_ansi(line), re.IGNORECASE) for line in move_lines)
            lines = move_lines if has_live_exits else await self._look_room_lines()
            if not lines:
                reason = f"live_room_look_unavailable_after_mapped_move:'{direction}'"
                self.db.upsert_bootstrap_step(
                    "route_to_chest", "failed", reason=reason, reply_text="\n".join(collected_replies)[:1000]
                )
                return {"step": "route_to_chest", "status": "failed", "reason": reason}

        r_key, title, text, exits = self._current_room_info(lines)
        reason = f"starter_chest_route_exceeded_hop_limit:got='{title}'"
        self.db.upsert_bootstrap_step(
            "route_to_chest", "failed", reason=reason, reply_text="\n".join(collected_replies)[:1000]
        )
        return {"step": "route_to_chest", "status": "failed", "reason": reason}

    async def _step_starter_chest(self) -> dict[str, Any]:
        route_step = self.db.get_bootstrap_step("route_to_chest")
        r_key, title, text, exits = self._current_room_info()
        if not self.is_chest_room_match(title, text, exits):
            lines = await self._look_room_lines()
            r_key, title, text, exits = self._current_room_info(lines)

        if route_step and route_step.get("status") == "failed" and not self.is_chest_room_match(title, text, exits):
            reason = "skipped:route_to_chest_failed"
            self.db.upsert_bootstrap_step("starter_chest", "skipped", reason=reason)
            return {"step": "starter_chest", "status": "skipped", "reason": reason}

        if not self.is_chest_room_match(title, text, exits):
            reason = f"not_in_chest_room:got='{title}'"
            self.db.upsert_bootstrap_step("starter_chest", "failed", reason=reason, reply_text=text[:400])
            return {"step": "starter_chest", "status": "failed", "reason": reason}

        res = await self.equipment.run_starter_chest_step(container_keyword="chest")
        if not res.get("ok"):
            reason = f"chest_failed:{res.get('reason') or 'unknown'}"
            self.db.upsert_bootstrap_step("starter_chest", "failed", reason=reason, detail=res)
            return {"step": "starter_chest", "status": "failed", "reason": reason}

        summary = (
            f"Chest gear collected: taken={len(res.get('items_taken') or [])}/"
            f"{res.get('listed_count', 0)}, worn={len(res.get('items_equipped') or {})}, "
            f"restricted={len(res.get('restricted') or [])}."
        )
        self.db.upsert_bootstrap_step(
            "starter_chest",
            "done",
            reason=summary,
            detail={
                "listed_count": res.get("listed_count", 0),
                "taken_count": len(res.get("items_taken") or []),
                "equipped": res.get("items_equipped") or {},
                "restricted": res.get("restricted") or [],
            },
        )
        return {"step": "starter_chest", "status": "done", "summary": summary, "detail": res}

    async def _step_move_to_smithy(self) -> dict[str, Any]:
        # Re-synchronize the room immediately before any movement; never route from a stale DB room.
        lines = await self._look_room_lines()
        if not lines:
            reason = "live_room_look_unavailable_before_smithy_move"
            self.db.upsert_bootstrap_step("move_to_smithy", "failed", reason=reason)
            return {"step": "move_to_smithy", "status": "failed", "reason": reason}
        r_key, title, text, exits = self._current_room_info(lines)
        if self.is_smithy_room_match(title, text, exits):
            summary = f"Already in smithy '{title}'."
            self.db.upsert_bootstrap_step("move_to_smithy", "done", reason=summary)
            return {"step": "move_to_smithy", "status": "done", "summary": summary}

        if not self.is_chest_room_match(title, text, exits):
            reason = f"cannot_move_to_smithy_from:'{title}'"
            self.db.upsert_bootstrap_step("move_to_smithy", "failed", reason=reason, reply_text=text[:400])
            return {"step": "move_to_smithy", "status": "failed", "reason": reason}

        if not self.is_smithy_room_match(title, text, exits):
            live_exits = self._live_exits_from_lines(lines)
            if "northeast" not in live_exits:
                reason = f"smithy_route_mismatch:no_live_northeast_exit (live_exits={sorted(live_exits)})"
                self.db.upsert_bootstrap_step("move_to_smithy", "failed", reason=reason)
                return {"step": "move_to_smithy", "status": "failed", "reason": reason}
            ok_m, m_lines = await self._move_and_capture("northeast")
            r_key, title, text, exits = self._current_room_info(m_lines)
            if not title and not m_lines:
                m_lines = await self._look_room_lines()
                r_key, title, text, exits = self._current_room_info(m_lines)
            if not ok_m or not self.is_smithy_room_match(title, text, exits):
                reason = f"smithy_verification_failed:got='{title}',exits={sorted(exits)}"
                self.db.upsert_bootstrap_step(
                    "move_to_smithy",
                    "failed",
                    reason=reason,
                    reply_text="\n".join(m_lines)[:400],
                )
                return {"step": "move_to_smithy", "status": "failed", "reason": reason}

        summary = f"Confirmed arrival at smithy '{title}'."
        self.db.upsert_bootstrap_step(
            "move_to_smithy",
            "done",
            reason=summary,
            reply_text=text[:400],
            detail={"room_key": r_key, "title": title, "exits": sorted(exits)},
        )
        return {"step": "move_to_smithy", "status": "done", "summary": summary}

    async def _confirm_weapon_skill_in_help(self, weapon_type: Optional[str]) -> Optional[str]:
        if not weapon_type:
            return None
        candidates = WEAPON_TYPE_TO_HELP_SKILL_CANDIDATES.get(weapon_type, (weapon_type,))

        # 1. Inspect help topics for matching weapon/skill name
        for cand in candidates:
            body = self.db.get_help_topic_body(cand)
            if body is None and not self.gate.is_on_cooldown(f"bootstrap:help:{cand}"):
                try:
                    res = await self.gate.send(f"help {cand}", cooldown_key=f"bootstrap:help:{cand}")
                    if res.outcome == "ok" and res.lines:
                        joined = "\n".join(strip_ansi(l) for l in res.lines)
                        low = joined.lower()
                        if "no help on" not in low:
                            body = joined
                            self.db.upsert_help_topic(
                                primary_keyword=cand.upper(),
                                min_level=0,
                                aliases=[cand.upper()],
                                keywords_raw=cand.upper(),
                                body_raw_ansi="\n".join(res.lines),
                                body_plain=joined,
                            )
                except FailedActionError:
                    pass
            if body and "no help on" not in body.lower():
                low_b = body.lower()
                if (
                    weapon_type in low_b
                    or cand in low_b
                    or "weapon" in low_b
                    or "skill" in low_b
                ):
                    return cand

        # 2. Check `help weapons` as fallback confirmation
        weapons_help = self.db.get_help_topic_body("weapons")
        if weapons_help is None and not self.gate.is_on_cooldown("bootstrap:help:weapons"):
            try:
                res = await self.gate.send("help weapons", cooldown_key="bootstrap:help:weapons")
                if res.outcome == "ok" and res.lines:
                    weapons_help = "\n".join(strip_ansi(l) for l in res.lines)
                    if "no help on" not in weapons_help.lower():
                        self.db.upsert_help_topic(
                            primary_keyword="WEAPONS",
                            min_level=0,
                            aliases=["WEAPONS"],
                            keywords_raw="WEAPONS",
                            body_raw_ansi="\n".join(res.lines),
                            body_plain=weapons_help,
                        )
            except FailedActionError:
                pass
        if weapons_help and "no help on" not in weapons_help.lower():
            wh_low = weapons_help.lower()
            for cand in candidates:
                if re.search(rf"\b{re.escape(cand)}\b", wh_low):
                    return cand

        return None

    def _fresh_inventory_counts(self, lines: Optional[list[str]]) -> Optional[Counter[str]]:
        """Return counts only from a clearly framed, non-desynchronized inventory response."""
        if self.equipment is None or not lines:
            return None
        cleaned = [strip_ansi(str(line)).strip() for line in lines if strip_ansi(str(line)).strip()]
        if not cleaned:
            return None
        lows = [line.lower() for line in cleaned]
        has_header = any(
            low.startswith("you are carrying")
            or re.search(r"\bcarrying\s*(?:\(\s*\d+\s*/|\s+\d+\s*/)", low)
            for low in lows
        )
        if not has_header:
            return None

        prior = self.db.get_inventory_snapshot()
        item_lines: list[str] = []
        for low in lows:
            if (
                low.startswith("you are carrying")
                or re.search(r"\bcarrying\s*(?:\(\s*\d+\s*/|\s+\d+\s*/)", low)
                or re.search(r"\bweight\s*:", low)
                or low in ("nothing", "nothing at all", "(empty)", "empty")
            ):
                continue
            item_lines.append(low)
        if any(line in ("ok", "ok.", "done") for line in item_lines):
            return None

        explicit_empty = any(
            ("nothing" in low and ("carrying" in low or low in ("nothing", "nothing at all")))
            or low in ("(empty)", "empty")
            for low in lows
        )
        explicit_zero = any(
            re.search(r"\bcarrying\s*(?:\(\s*0\s*/|\s+0\s*/)", low)
            for low in lows
        )
        if not item_lines and prior and not (explicit_empty or explicit_zero):
            return None
        if self.equipment.is_false_empty_inventory_sync(cleaned, prior_snapshot=prior):
            return None

        snapshot = self.equipment.parse_inventory_output(cleaned)
        return Counter(str(item.get("name") or "") for item in snapshot.items if item.get("name"))

    async def _step_starter_smithy(self) -> dict[str, Any]:
        # Confirm the current room immediately before the non-idempotent weapon request.
        lines = await self._look_room_lines()
        if not lines:
            reason = "live_room_look_unavailable_before_weapon_request"
            self.db.upsert_bootstrap_step("starter_smithy", "failed", reason=reason)
            return {"step": "starter_smithy", "status": "failed", "reason": reason}
        r_key, title, text, exits = self._current_room_info(lines)
        if not self.is_smithy_room_match(title, text, exits):
            reason = f"skipped:not_in_smithy (room='{title}')"
            self.db.upsert_bootstrap_step("starter_smithy", "failed", reason=reason)
            return {"step": "starter_smithy", "status": "failed", "reason": reason}

        st = self.db.get_character_state()
        char_name = st.get("char_name")
        class_name = str(st.get("class_name") or "Unknown")

        existing_wield = self.db.get_equipped_gear("wield") or self.db.get_equipped_gear("dual_wield")
        if existing_wield:
            w_name = str(existing_wield[0].get("item_name") or "equipped weapon")
            summary = f"Already wielding '{w_name}'; skipping Gurg weapon request."
            self.db.upsert_bootstrap_step("starter_smithy", "done", reason=summary, detail={"weapon_name": w_name, "wielded": True})
            return {"step": "starter_smithy", "status": "done", "summary": summary}

        # Capture a fresh, well-framed inventory baseline BEFORE asking for a weapon.
        before_counts: Optional[Counter[str]] = None
        try:
            ires0 = await self.gate.send("inventory", cooldown_key="bootstrap:smithy:inv_before", respect_cooldown=False)
            if ires0.outcome == "ok":
                before_counts = self._fresh_inventory_counts(ires0.lines)
        except FailedActionError:
            pass
        if before_counts is None:
            reason = "inventory_baseline_unavailable_before_weapon_request"
            self.db.upsert_bootstrap_step("starter_smithy", "failed", reason=reason)
            return {"step": "starter_smithy", "status": "failed", "reason": reason}

        all_replies: list[str] = []
        gained_weapon: Optional[str] = None
        last_ask_ts: Optional[float] = None

        # Send once; retry at most 2 more times (3 total), strictly >= 30s apart
        from dod_bot_pkg.hunting import parse_npc_instruction_line

        tried_followups: set[str] = set()
        for attempt in range(3):
            if attempt > 0 and last_ask_ts is not None:
                wait_needed = max(0.0, 30.0 - (self._clock() - last_ask_ts))
                if wait_needed > 0:
                    await self._sleep(wait_needed)
                # Ensure >=30s elapsed even if clock didn't advance cleanly
            last_ask_ts = self._clock()
            filtered: list[str] = []
            try:
                sres = await self.gate.send(
                    "say I need a weapon",
                    cooldown_key=f"bootstrap:smithy:say:{attempt}",
                    respect_cooldown=False,
                )
                filtered = [
                    strip_ansi(l).strip()
                    for l in (sres.lines or [])
                    if strip_ansi(l).strip() and not self.equipment.is_gurg_greeting_line(l)
                ]
                all_replies.extend(filtered)
            except FailedActionError as exc:
                all_replies.append(f"failed:{exc}")

            # Judge success STRICTLY by a fresh inventory delta. If reconciliation
            # is unavailable or an unexpected item moved, never repeat the request.
            after_counts: Optional[Counter[str]] = None
            try:
                ires1 = await self.gate.send(
                    "inventory",
                    cooldown_key=f"bootstrap:smithy:inv_after:{attempt}",
                    respect_cooldown=False,
                )
                if ires1.outcome == "ok":
                    after_counts = self._fresh_inventory_counts(ires1.lines)
            except FailedActionError:
                pass
            if after_counts is None:
                reason = "inventory_reconciliation_unavailable_after_weapon_request"
                self.db.upsert_bootstrap_step(
                    "starter_smithy", "failed", reason=reason,
                    reply_text="\n".join(all_replies)[:600],
                )
                return {"step": "starter_smithy", "status": "failed", "reason": reason}
            delta = after_counts - before_counts
            if delta:
                gained_weapon = self._select_weapon_from_delta(delta)
                if gained_weapon:
                    break
                reason = "unexpected_inventory_change_after_weapon_request"
                self.db.upsert_bootstrap_step(
                    "starter_smithy", "failed", reason=reason,
                    reply_text="\n".join(all_replies)[:600],
                    detail={"inventory_delta": list(delta.elements())},
                )
                return {"step": "starter_smithy", "status": "failed", "reason": reason}

            # Check Gurg's reply for a follow-up quoted / "say <phrase>" instruction and say it once
            followup_info: Optional[dict[str, str]] = None
            for fline in filtered:
                cand_info = parse_npc_instruction_line(fline, context="starter_flow")
                if cand_info and cand_info["phrase"].lower() != "i need a weapon":
                    followup_info = cand_info
                    break
            if followup_info is None and filtered:
                cand_info = parse_npc_instruction_line("\n".join(filtered), context="starter_flow")
                if cand_info and cand_info["phrase"].lower() != "i need a weapon":
                    followup_info = cand_info

            if followup_info is not None:
                phrase = followup_info["phrase"]
                npc_name = "Gurg" if followup_info["npc"] == "unknown" else followup_info["npc"]
                if phrase.lower() not in tried_followups:
                    tried_followups.add(phrase.lower())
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
                            cooldown_key=f"bootstrap:smithy:followup:{attempt}",
                            respect_cooldown=False,
                        )
                        f_lines = [
                            strip_ansi(l).strip()
                            for l in (fres.lines or [])
                            if strip_ansi(l).strip() and not self.equipment.is_gurg_greeting_line(l)
                        ]
                        all_replies.extend(f_lines)
                    except FailedActionError as exc:
                        all_replies.append(f"followup_failed:{exc}")

                    after_counts2: Optional[Counter[str]] = None
                    try:
                        ires2 = await self.gate.send(
                            "inventory",
                            cooldown_key=f"bootstrap:smithy:inv_followup:{attempt}",
                            respect_cooldown=False,
                        )
                        if ires2.outcome == "ok":
                            after_counts2 = self._fresh_inventory_counts(ires2.lines)
                    except FailedActionError:
                        pass
                    if after_counts2 is None:
                        reason = "inventory_reconciliation_unavailable_after_followup"
                        self.db.upsert_bootstrap_step(
                            "starter_smithy", "failed", reason=reason,
                            reply_text="\n".join(all_replies)[:600],
                        )
                        return {"step": "starter_smithy", "status": "failed", "reason": reason}
                    delta2 = after_counts2 - before_counts
                    if delta2:
                        gained_weapon = self._select_weapon_from_delta(delta2)
                        if gained_weapon:
                            self.db.mark_npc_instruction_outcome(
                                npc=npc_name,
                                phrase=phrase,
                                context="starter_flow",
                                used=True,
                                outcome="weapon_granted",
                            )
                            break
                        reason = "unexpected_inventory_change_after_followup"
                        self.db.upsert_bootstrap_step(
                            "starter_smithy", "failed", reason=reason,
                            reply_text="\n".join(all_replies)[:600],
                            detail={"inventory_delta": list(delta2.elements())},
                        )
                        return {"step": "starter_smithy", "status": "failed", "reason": reason}
                    self.db.mark_npc_instruction_outcome(
                        npc=npc_name,
                        phrase=phrase,
                        context="starter_flow",
                        used=True,
                        outcome="no_inventory_change",
                    )

        if not gained_weapon:
            reason = "no_new_weapon_in_inventory_after_3_attempts"
            self.db.upsert_bootstrap_step(
                "starter_smithy",
                "failed",
                reason=reason,
                reply_text="\n".join(all_replies)[:600],
            )
            return {"step": "starter_smithy", "status": "failed", "reason": reason}

        # Wield and verify via `equipment`
        cands = self.equipment.derive_keyword_candidates(gained_weapon, max_candidates=3)
        wielded_msg_ok = False
        wielded_keyword: Optional[str] = None
        wield_replies: list[str] = []
        exam_lines: list[str] = []
        wield_refusal_tokens = (
            "cannot wield",
            "can't wield",
            "do not have",
            "don't have",
            "too heavy",
            "wrong class",
            "not a weapon",
            "you can't",
            "cannot",
            "huh?",
        )
        for kw in cands:
            try:
                wres = await self.gate.send(
                    f"wield {kw}", cooldown_key=f"bootstrap:smithy:wield:{kw}", respect_cooldown=False
                )
                w_plain = "\n".join(strip_ansi(l).strip() for l in (wres.lines or []) if strip_ansi(l).strip())
                if w_plain:
                    wield_replies.append(w_plain)
                w_low = w_plain.lower()
                if (
                    wres.outcome == "ok"
                    and w_low
                    and not any(tok in w_low for tok in wield_refusal_tokens)
                    and ("wield" in w_low or "hold" in w_low or "grab" in w_low)
                ):
                    wielded_msg_ok = True
                    wielded_keyword = kw
                    break
            except FailedActionError:
                continue

        eq_verified = False
        eq_output_seen = False
        try:
            eqres = await self.gate.send("equipment", cooldown_key="bootstrap:smithy:equip", respect_cooldown=False)
            if eqres.outcome == "ok" and eqres.lines:
                eq_output_seen = True
                worn_map = self.equipment.parse_equipment_output(eqres.lines)
                wielded_name = (worn_map.get("wield") or "").strip()
                if wielded_name and (
                    gained_weapon.lower() in wielded_name.lower()
                    or wielded_name.lower() in gained_weapon.lower()
                ):
                    eq_verified = True
        except FailedActionError:
            pass

        wielded = bool(eq_verified or (wielded_msg_ok and not eq_output_seen))

        # Keep the exact keyword the server accepted; earlier candidates may have been rejected.
        active_keyword = wielded_keyword or cands[0]

        # Inspect weapon for type before checking `help` for skill
        try:
            exres = await self.gate.send(f"examine {active_keyword}", cooldown_key=f"bootstrap:smithy:exam:{active_keyword}", respect_cooldown=False)
            if exres.outcome == "ok" and exres.lines:
                exam_lines = [strip_ansi(l).strip() for l in exres.lines if strip_ansi(l).strip()]
        except FailedActionError:
            pass

        w_type = detect_weapon_type(gained_weapon, "\n".join(exam_lines))
        w_skill = await self._confirm_weapon_skill_in_help(w_type)

        item_key = self.db.upsert_item(
            name=gained_weapon,
            keywords=",".join(cands),
            item_type="weapon",
            wear_location="wield",
            source="Gurg",
            raw_identify_text="\n".join(exam_lines) if exam_lines else None,
            increment_seen=True,
        )
        if not self.equipment.is_identify_capable():
            self.db.enqueue_identify_item(item_key, gained_weapon, active_keyword, source="Gurg")
        if wielded:
            self.db.upsert_equipped_gear(
                slot="wield",
                item_key=item_key,
                item_name=gained_weapon,
                keyword=active_keyword,
                score=1.0,
            )

        reply_text = "\n".join(all_replies)
        self.db.record_starter_weapon(
            char_name=char_name,
            class_name=class_name,
            weapon_name=gained_weapon,
            weapon_type=w_type,
            weapon_skill=w_skill,
            reply_text=reply_text,
        )
        summary = (
            f"Received '{gained_weapon}' (type={w_type or 'unknown'}, "
            f"skill={w_skill or 'unconfirmed'}, wielded={wielded}, eq_verified={eq_verified})."
        )
        if not wielded:
            reason = "weapon_not_wielded"
            self.db.upsert_bootstrap_step(
                "starter_smithy",
                "failed",
                reason=reason,
                reply_text="\n".join(all_replies + wield_replies)[:600],
                detail={
                    "weapon_name": gained_weapon,
                    "weapon_type": w_type,
                    "weapon_skill": w_skill,
                    "wielded": False,
                    "eq_verified": eq_verified,
                },
            )
            return {"step": "starter_smithy", "status": "failed", "reason": reason}

        self.db.upsert_bootstrap_step(
            "starter_smithy",
            "done",
            reason=summary,
            reply_text=reply_text[:600],
            detail={
                "weapon_name": gained_weapon,
                "weapon_type": w_type,
                "weapon_skill": w_skill,
                "wielded": wielded,
                "eq_verified": eq_verified,
            },
        )
        return {"step": "starter_smithy", "status": "done", "summary": summary}

    @staticmethod
    def _select_weapon_from_delta(delta: Counter[str]) -> Optional[str]:
        """Select a newly acquired weapon from inventory delta, ignoring non-weapon items."""
        non_weapon_tokens = (
            "bread",
            "ration",
            "pie",
            "apple",
            "pear",
            "fig",
            "herring",
            "steak",
            "waterskin",
            "flask",
            "canteen",
            "bottle",
            "torch",
            "lantern",
            "scroll",
            "potion",
            "bag",
            "sack",
            "pack",
            "backpack",
            "coins",
            "copper",
            "gold",
            "silver",
            "key",
        )
        candidates = list(dict.fromkeys(delta.elements()))
        for cand in candidates:
            if detect_weapon_type(cand) is not None:
                return cand
        for cand in candidates:
            low = cand.lower()
            if not any(re.search(rf"\b{re.escape(tok)}\b", low) for tok in non_weapon_tokens):
                return cand
        return None

    async def _step_set_recall(self) -> dict[str, Any]:
        # Check `help recall` first (never guess)
        help_recall = self.db.get_help_topic_body("recall")
        if help_recall is None:
            try:
                hres = await self.gate.send("help recall", cooldown_key="bootstrap:help:recall", respect_cooldown=False)
                if hres.outcome == "ok" and hres.lines:
                    help_recall = "\n".join(strip_ansi(l) for l in hres.lines)
                    self.db.upsert_help_topic(
                        primary_keyword="RECALL",
                        min_level=0,
                        aliases=["RECALL"],
                        keywords_raw="RECALL",
                        body_raw_ansi="\n".join(hres.lines),
                        body_plain=help_recall,
                    )
            except FailedActionError:
                pass

        # Extract candidate set-recall command only if documented in help or try safe query
        replies: list[str] = []
        if help_recall:
            replies.append(help_recall[:300])

        chosen_cmd: Optional[str] = None
        probe_attempted = False
        probe_err: Optional[str] = None
        bad_recall_tokens = (
            "invalid",
            "huh?",
            "cannot",
            "can't",
            "failed",
            "not set",
            "no such",
            "unknown",
        )
        if help_recall:
            m_cmd = re.search(
                r"\b(recall\s+set|setrecall|home\s+set|recall\s+1)\b",
                help_recall,
                re.IGNORECASE,
            )
            if m_cmd:
                probe_attempted = True
                probe_cmd = m_cmd.group(1).strip().lower()
                try:
                    rres = await self.gate.send(probe_cmd, cooldown_key="bootstrap:recall:probe", respect_cooldown=False)
                    r_plain = "\n".join(strip_ansi(l) for l in (rres.lines or [])).strip()
                    replies.append(r_plain)
                    r_low = r_plain.lower()
                    if rres.outcome != "ok" or not r_low or any(tok in r_low for tok in bad_recall_tokens):
                        probe_err = rres.failure_reason or "recall_probe_refused"
                    elif "1 -- hilorex" in r_low or "hilorex" in r_low:
                        if probe_cmd.endswith(" 1"):
                            if ("recall point set" in r_low or "set to" in r_low or "hilorex" in r_low) and "choose recall" not in r_low:
                                chosen_cmd = probe_cmd
                            else:
                                probe_err = "recall_1_unconfirmed"
                        else:
                            sel_res = await self.gate.send("1", cooldown_key="bootstrap:recall:select1", respect_cooldown=False)
                            sel_plain = "\n".join(strip_ansi(l) for l in (sel_res.lines or [])).strip()
                            replies.append(sel_plain)
                            sel_low = sel_plain.lower()
                            if (
                                sel_res.outcome == "ok"
                                and sel_low
                                and not any(tok in sel_low for tok in bad_recall_tokens)
                                and ("recall" in sel_low or "hilorex" in sel_low or "set" in sel_low)
                            ):
                                chosen_cmd = f"{probe_cmd} -> 1"
                            else:
                                probe_err = sel_res.failure_reason or "recall_selection_unconfirmed"
                    else:
                        probe_err = "hilorex_not_in_recall_menu"
                except FailedActionError as exc:
                    replies.append(f"failed:{exc}")
                    probe_err = str(exc)

        if chosen_cmd:
            self.db.set_kv("recall_choice", {"option": "1 -- Hilorex", "command": chosen_cmd})
            summary = f"Set recall to 1 -- Hilorex via '{chosen_cmd}'."
            self.db.upsert_bootstrap_step(
                "set_recall", "done", reason=summary, reply_text="\n".join(replies)[:500], detail={"command": chosen_cmd}
            )
            return {"step": "set_recall", "status": "done", "summary": summary, "command": chosen_cmd}

        if probe_attempted:
            reason = probe_err or "recall_set_unconfirmed"
            self.db.upsert_bootstrap_step(
                "set_recall", "failed", reason=reason, reply_text="\n".join(replies)[:500]
            )
            return {"step": "set_recall", "status": "failed", "reason": reason}

        reason = "no_recall_menu_command_confirmed_in_help"
        self.db.upsert_bootstrap_step(
            "set_recall", "skipped", reason=reason, reply_text="\n".join(replies)[:500]
        )
        return {"step": "set_recall", "status": "skipped", "reason": reason}

    async def _step_practice_skills(self) -> dict[str, Any]:
        res = await self.skills.train_unlocked_skills(mapper=self.mapper)
        trained = res.get("trained") or []
        if res.get("ok") or trained:
            summary = f"Practiced {len(trained)} skill(s)."
            self.db.upsert_bootstrap_step(
                "practice_skills", "done", reason=summary, detail=res
            )
            return {"step": "practice_skills", "status": "done", "summary": summary}

        reason = str(res.get("reason") or "no_trainable_skills_or_trainer_unmapped")
        self.db.upsert_bootstrap_step("practice_skills", "skipped", reason=reason, detail=res)
        return {"step": "practice_skills", "status": "skipped", "reason": reason}

    async def _step_finalize(self) -> dict[str, Any]:
        if self.quests is not None and hasattr(self.quests, "refresh_quests") and not self.db.get_quests():
            try:
                await self.quests.refresh_quests()
            except Exception:
                pass
        ok_pre, blocked_reasons = self._finalize_prereqs_ok()
        if not ok_pre:
            self.db.set_kv("bootstrap_done", False)
            self.db.set_kv("bootstrap_blocked_reasons", blocked_reasons)
            reason = "; ".join(blocked_reasons)[:500]
            self.db.upsert_bootstrap_step(
                "finalize",
                "blocked",
                reason=reason,
                detail={"blocked_reasons": blocked_reasons},
            )
            self.write_bootstrap_report()
            return {
                "step": "finalize",
                "status": "blocked",
                "blocked_reasons": blocked_reasons,
                "summary": f"Starter bootstrap blocked: {reason}",
            }

        self.db.set_kv("bootstrap_blocked_reasons", [])
        self.db.set_kv("bootstrap_done", True)
        self.db.upsert_bootstrap_step(
            "finalize", "done", reason="Bootstrap complete; transitioning to safe levelling."
        )
        self.write_bootstrap_report()
        return {"step": "finalize", "status": "done", "summary": "Starter bootstrap complete; ready to level."}

    # ------------------------------------------------------------------
    # Report Writer (`docs/bootstrap_report.txt`)
    # ------------------------------------------------------------------
    def write_bootstrap_report(self, path: Optional[str] = None) -> str:
        target = Path(path or self.report_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        st = self.db.get_character_state()
        steps_by_name = {r["step_name"]: r for r in self.db.get_bootstrap_steps()}
        equipped = self.db.get_equipped_gear()
        restrictions = self.db.get_item_restrictions(st.get("class_name"))
        weapons = self.db.get_starter_weapons()
        queued = self.db.get_pending_identify_queue(limit=100)
        stats_cnt = self.db.get_item_stats_count()
        ident_cap = self.equipment.is_identify_capable() if hasattr(self.equipment, "is_identify_capable") else False
        skips = self.db.get_kv("data_gate_skips", {}) or {}
        recall_choice = self.db.get_kv("recall_choice")

        lines: list[str] = [
            "Dawn of Demise — Starter Bootstrap & Data Gates Report",
            "=" * 58,
            f"Character: {st.get('char_name') or 'Unknown'} | Class: {st.get('class_name') or 'Unknown'} | Level: {st.get('level') or '?'}",
            f"Bootstrap Done: {bool(self.db.get_kv('bootstrap_done'))}",
            f"Identify Status: capable={ident_cap} | item_stats_rows={stats_cnt} | identify_queue_pending={len(queued)}",
            f"Recall Choice: {json.dumps(recall_choice) if recall_choice else 'not_set'}",
            "",
            "1. Bootstrap Steps:",
        ]
        for sname in self.ORDERED_STEPS:
            row = steps_by_name.get(sname)
            if not row:
                lines.append(f"  - {sname}: pending")
                continue
            reply_snipp = (row.get("reply_text") or "").replace("\n", " | ").strip()
            if len(reply_snipp) > 180:
                reply_snipp = reply_snipp[:177] + "..."
            lines.append(
                f"  - {sname}: [{row['status']}] reason={row.get('reason') or ''}"
                + (f" | reply={reply_snipp}" if reply_snipp else "")
            )

        lines.extend(["", "2. Items Worn (equipped_gear):"])
        if not equipped:
            lines.append("  (none)")
        else:
            for g in equipped:
                lines.append(f"  - <{g['slot']}> {g['item_name']} (score={g.get('score')})")

        lines.extend(["", "3. Class/Item Restrictions Skipped:"])
        if not restrictions:
            lines.append("  (none)")
        else:
            for r in restrictions:
                lines.append(f"  - {r['item_name']} ({r['class_name']}): {r['reason']}")

        lines.extend(["", "4. Starter Weapon(s):"])
        if not weapons:
            lines.append("  (none)")
        else:
            for w in weapons:
                lines.append(
                    f"  - {w['weapon_name']} [class={w['class_name']}, type={w.get('weapon_type') or '?'}, "
                    f"skill={w.get('weapon_skill') or 'unconfirmed'}] | reply={str(w.get('reply_text') or '').replace(chr(10), ' ')[:140]}"
                )

        lines.extend(["", "5. Data Gate Skips (Gear Run / Boss Readiness / Charisma Swap):"])
        if not skips:
            if not ident_cap and stats_cnt < 10:
                lines.append("  - skipped: no item data (item_stats < 10 and identify_capable=False)")
            else:
                lines.append("  (none)")
        else:
            for gate_k, gate_reason in sorted(skips.items()):
                lines.append(f"  - {gate_k}: {gate_reason}")

        content = "\n".join(lines) + "\n"
        target.write_text(content, encoding="utf-8")
        return content
