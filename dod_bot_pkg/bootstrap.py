"""New-character starter bootstrap for Dawn of Demise (Python 3.10+ stdlib only).

Runs automatically before normal planning for level 1-2 characters with no gear
(typically right after LoginManager answers "say no" to Hilorex):
1. Captures starter guide (`say no` response + `help start`) and extracts facts.
2. Walks the verified Academy route (confirming each room by title, text, and
   exits — NEVER by vnum alone, aborting the step on any mismatch):
   Magical Room -> northeast -> Avatar of Hilorex (optional `bow`) -> northeast
   -> Chest room (#1731 "Plain Underground Room, before the Smithy")
   -> northeast -> Hilorex's Smithy (#1732 "Hilorex's Smithy").
3. Chest: `look in chest`, take 1 of each (max 3 keyword attempts), wear/wield,
   verify with `equipment`, queue for `identify`, record class restrictions.
4. Smithy: ignore Gurg greeting, send `say I need a weapon` once, verify success
   strictly by inventory delta (not fixed wording), retry max 2 times >= 30s apart,
   wield & verify via `equipment`, link weapon type to weapon skill ONLY if
   confirmed in `help`, and persist in `starter_weapons`.
5. After Gurg grants and the weapon is verified wielded, backtrack southwest
   from the Smithy to the renewable chest, then southwest again to the named
   Avatar of Hilorex. Verify the actual room after each move.
6. Set recall to `"1 -- Hilorex"` when offered, then practice unlocked skills.
7. Finalize bootstrap only while the character is confirmed at the Avatar; then
   let the planner follow the Avatar's observed upward/north exit and westward
   room graph to search for suitable mobs. Never fight in the safe Avatar room.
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
    "return_to_avatar",
    "starter_hunting_route",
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


class BootstrapManager:
    """Resumable SQLite-checkpointed starter bootstrap pipeline."""

    ORDERED_STEPS = ORDERED_BOOTSTRAP_STEPS
    MAX_STEP_ATTEMPTS = 3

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

    def _has_starter_armor(self) -> bool:
        non_armor = {"wield", "wielded", "main_hand", "weapon", "dual_wield", "light"}
        slots = {
            str(row.get("slot") or "").strip().lower()
            for row in self.db.get_equipped_gear()
            if str(row.get("slot") or "").strip().lower() not in non_armor
        }
        return len(slots) >= 2

    def _has_wielded_weapon(self) -> bool:
        return bool(
            self.db.get_equipped_gear("wield")
            or self.db.get_equipped_gear("dual_wield")
        )

    def _is_current_avatar_room(self, title: str, text: str) -> bool:
        """The real Avatar return/hub is Underground Hideout (#1716)."""
        if self.is_avatar_of_hilorex_room_match(title, text):
            return True
        state = self.db.get_character_state()
        try:
            vnum = int(state.get("room_vnum") or 0)
        except (TypeError, ValueError):
            vnum = 0
        room_title = str(title or state.get("room_title") or "").strip().lower()
        area = str(state.get("room_area") or "").strip().lower()
        return (
            vnum == 1716
            and room_title == "underground hideout"
            and area == "hobgoblin keep"
        )

    def _unified_room_key_for_vnum(self, vnum: int) -> Optional[str]:
        """Resolve a known destination from live rooms plus the static Cartobot map."""
        try:
            _, room_meta = self.db.get_unified_adjacency(
                include_cartobot=True,
                include_unverified=True,
            )
        except Exception:
            room_meta = {}
        candidates = [
            (str(key), meta)
            for key, meta in room_meta.items()
            if int(meta.get("vnum") or 0) == int(vnum)
        ]
        candidates.sort(
            key=lambda item: (
                bool(item[1].get("is_virtual_cartobot")),
                not bool(item[1].get("visited")),
                item[0],
            )
        )
        if candidates:
            return candidates[0][0]
        row = self.db.conn.execute(
            "SELECT name, area FROM cartobot_rooms WHERE vnum = ? LIMIT 1",
            (int(vnum),),
        ).fetchone()
        if row:
            return f"{int(vnum)}::{row['name']}::{row['area']}"
        return None

    async def _navigate_to_vnum(self, vnum: int, *, max_steps: int = 12) -> dict[str, Any]:
        """Plan with repository topology, but verify each actual move in the live MUD."""
        state = self.db.get_character_state()
        if int(state.get("room_vnum") or 0) == int(vnum):
            return {
                "arrived": True,
                "steps": 0,
                "target_vnum": int(vnum),
                "already_there": True,
            }
        current_key = str(
            state.get("room_key")
            or getattr(self.mapper, "current_room_key", "")
            or ""
        )
        if not current_key:
            current_key = str(await self.mapper.sync_current_room() or "")
        goal_key = self._unified_room_key_for_vnum(vnum)
        if not current_key or not goal_key:
            return {
                "arrived": False,
                "steps": 0,
                "reason": "missing_current_or_cartobot_room_key",
                "current_room_key": current_key,
                "goal_room_key": goal_key,
                "target_vnum": int(vnum),
            }
        result = await self.mapper.navigate_to(
            goal_key,
            max_steps=max_steps,
            avoid_dangerous=True,
            allow_cartobot=True,
        )
        final_state = self.db.get_character_state()
        arrived = (
            int(final_state.get("room_vnum") or 0) == int(vnum)
            or str(final_state.get("room_key") or "") == goal_key
        )
        if not arrived:
            look_lines = await self._look_room_lines()
            final_state = self.db.get_character_state()
            arrived = (
                int(final_state.get("room_vnum") or 0) == int(vnum)
                or str(final_state.get("room_key") or "") == goal_key
            )
            if look_lines:
                result = {
                    **(result if isinstance(result, dict) else {}),
                    "verification_look": look_lines[:20],
                }
        return {
            **(result if isinstance(result, dict) else {}),
            "arrived": bool(arrived),
            "target_vnum": int(vnum),
            "goal_room_key": goal_key,
            "final_state": final_state,
        }

    def is_in_or_near_hilorex(self, player_state: Optional[dict[str, Any]] = None) -> bool:
        """Return True iff the character is in Academy of Hilorex (#1729-#1732) or has a verified path there."""
        st = player_state or self.db.get_character_state()
        r_key, title, text, exits = self._current_room_info()
        vnum = st.get("room_vnum")
        area_low = str(st.get("room_area") or "").strip().lower()
        if "hilorex" in area_low:
            return True
        if (
            vnum is not None
            and area_low == "hobgoblin keep"
            and int(vnum) in (1715, 1716, 1729, 1730, 1731, 1732)
        ):
            return True
        if (
            self.is_magical_room_match(title, text)
            or self.is_hilorex_room_match(title, text)
            or self.is_chest_room_match(title, text, exits)
            or self.is_smithy_room_match(title, text, exits)
        ):
            return True
        if r_key:
            rows = self.db.conn.execute(
                """
                SELECT room_key FROM rooms
                WHERE vnum IN (1729, 1730, 1731, 1732)
                   OR LOWER(area) LIKE '%hilorex%'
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
        if bool(self.db.get_kv("bootstrap_done")):
            return False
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
                if next_s in (
                    "return_to_avatar", "starter_hunting_route",
                    "set_recall", "practice_skills", "finalize",
                ):
                    return True
            return False

        if bool(self.db.get_kv("bootstrap_started")):
            return True

        say_no_done = bool(self.db.get_kv("hilorex_say_no_done")) or bool(
            self.db.get_kv("hilorex_new_char_prompt_seen")
        )
        if say_no_done:
            return True

        # Armor-only starter loadouts are incomplete. Testi already had many
        # armor slots, but no wielded weapon; bootstrap must still reach Gurg.
        if lvl is not None and int(lvl) <= 2 and not self._has_wielded_weapon():
            return True
        return False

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
        has_chest_or_gear = (
            self._has_baseline_gear()
            or self._has_starter_armor()
            or bool(self.db.get_kv("starter_chest_empty_verified"))
        )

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

        avatar_row = steps_by_name.get("return_to_avatar")
        if avatar_row and str(avatar_row.get("status") or "").lower() == "done":
            try:
                avatar_detail = json.loads(avatar_row.get("detail_json") or "{}")
            except Exception:
                avatar_detail = {}
            avatar_vnum = int(avatar_detail.get("room_vnum") or 0)
            avatar_ok = bool(
                avatar_detail.get("avatar_confirmed")
                or avatar_vnum == 1716
                or "avatar of hilorex" in str(avatar_detail.get("title") or "").lower()
            )
            if not avatar_ok:
                reasons.append("return_to_avatar_not_confirmed_at_underground_hideout_1716")

        hunt_row = steps_by_name.get("starter_hunting_route")
        if hunt_row and str(hunt_row.get("status") or "").lower() == "done":
            try:
                hunt_detail = json.loads(hunt_row.get("detail_json") or "{}")
            except Exception:
                hunt_detail = {}
            hunt_path = [str(x).strip().lower() for x in (hunt_detail.get("path") or [])]
            if (
                hunt_path != ["up", "west"]
                or int(hunt_detail.get("room_vnum") or 0) != 1605
                or not bool(hunt_detail.get("live_verified"))
            ):
                reasons.append("starter_hunting_route_not_live_verified_at_1605")

        return len(reasons) == 0, reasons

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
        has_chest_or_gear = (
            self._has_baseline_gear()
            or self._has_starter_armor()
            or bool(self.db.get_kv("starter_chest_empty_verified"))
        )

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
                if name in ("route_to_chest", "starter_chest") and has_chest_or_gear:
                    continue
                if name in ("move_to_smithy", "starter_smithy") and has_wield:
                    continue
                return name
            if st_val == "failed":
                # A transient timeout/transport mismatch must not permanently
                # strand bootstrap. Retry the same idempotent step at most three
                # total attempts, then let finalize record a hard blocker.
                attempts = self.db.get_kv("bootstrap_step_attempts", {}) or {}
                try:
                    used = int(attempts.get(name, 1))
                except (TypeError, ValueError):
                    used = 1
                if used < self.MAX_STEP_ATTEMPTS:
                    return name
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

    async def _move_and_capture(self, direction: str) -> tuple[bool, list[str]]:
        """Move 1 step via mapper/CommandGate and return (ok, plain_lines)."""
        if self.mapper is not None and hasattr(self.mapper, "step_move"):
            ok, room_key = await self.mapper.step_move(direction)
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
            area_hint = st.get("room_area") or (
                "Academy of Hilorex"
                if st.get("room_vnum") in (1729, 1730, 1731, 1732)
                else "Unknown Area"
            )
            try:
                synced_key = await self.mapper.sync_current_room(current_area=str(area_hint))
                if synced_key:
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
            # The renewable chest has 13 distinct starter items. At the live
            # runner's enforced 2s command interval, even one GET + one WEAR
            # per item needs >50s, before keyword fallbacks and final equipment
            # reconciliation. A 45s timeout abandons the loop mid-loadout.
            return max(self.step_timeout_sec, 180.0)
        if step == "starter_smithy" and self.step_timeout_sec >= 10.0:
            # Gurg allows up to 2 retries >= 30s apart (>60s elapsed); avoid false 45s timeout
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

        attempts = dict(self.db.get_kv("bootstrap_step_attempts", {}) or {})
        try:
            attempts[step] = int(attempts.get(step, 0)) + 1
        except (TypeError, ValueError):
            attempts[step] = 1
        self.db.set_kv("bootstrap_step_attempts", attempts)

        self.step_active = True
        self.active_step = step
        eff_timeout = self._effective_step_timeout(step)
        try:
            coro = self._dispatch_step(step)
            result = await asyncio.wait_for(coro, timeout=eff_timeout)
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
        if step == "return_to_avatar":
            return await self._step_return_to_avatar()
        if step == "starter_hunting_route":
            return await self._step_starter_hunting_route()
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
        """Skip the renewable chest when sufficient starter armor is already equipped."""
        if self._has_starter_armor():
            summary = "Existing equipped starter armor is sufficient; chest revisit skipped."
            detail = {
                "equipped_armor_slots": sorted(
                    str(row.get("slot") or "")
                    for row in self.db.get_equipped_gear()
                    if str(row.get("slot") or "").lower()
                    not in {"wield", "wielded", "main_hand", "weapon", "dual_wield", "light"}
                )
            }
            self.db.upsert_bootstrap_step("route_to_chest", "done", reason=summary, detail=detail)
            return {"step": "route_to_chest", "status": "done", "summary": summary, "detail": detail}

        route = await self._navigate_to_vnum(1731, max_steps=10)
        lines = await self._look_room_lines()
        room_key, title, text, exits = self._current_room_info(lines)
        state = self.db.get_character_state()
        arrived = bool(route.get("arrived")) and (
            int(state.get("room_vnum") or 0) == 1731
            or self.is_chest_room_match(title, text, exits)
        )
        if not arrived:
            reason = f"cartobot_route_to_chest_unverified:{route.get('reason') or title}"
            self.db.upsert_bootstrap_step(
                "route_to_chest", "failed", reason=reason,
                reply_text="\\n".join(lines)[:500], detail=route,
            )
            return {"step": "route_to_chest", "status": "failed", "reason": reason}
        summary = f"Reached and live-verified starter chest room '{title}'."
        detail = {
            "room_key": room_key,
            "title": title,
            "room_vnum": state.get("room_vnum"),
            "route": route,
        }
        self.db.upsert_bootstrap_step(
            "route_to_chest", "done", reason=summary,
            reply_text="\\n".join(lines)[:500], detail=detail,
        )
        return {"step": "route_to_chest", "status": "done", "summary": summary, "detail": detail}

    async def _step_starter_chest(self) -> dict[str, Any]:
        if self._has_starter_armor():
            reason = "skipped:existing_equipped_starter_armor_already_sufficient"
            self.db.upsert_bootstrap_step(
                "starter_chest",
                "skipped",
                reason=reason,
                detail={
                    "equipped_slots": sorted(
                        str(row.get("slot") or "")
                        for row in self.db.get_equipped_gear()
                        if str(row.get("slot") or "").lower()
                        not in {"wield", "wielded", "main_hand", "weapon", "dual_wield", "light"}
                    )
                },
            )
            return {"step": "starter_chest", "status": "skipped", "reason": reason}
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
        """Route to Gurg using the unified map, then verify Smithy's live room identity."""
        lines = await self._look_room_lines()
        room_key, title, text, exits = self._current_room_info(lines)
        state = self.db.get_character_state()
        if int(state.get("room_vnum") or 0) == 1732 or self.is_smithy_room_match(title, text, exits):
            summary = f"Already in live-verified Smithy '{title}'."
            detail = {"room_key": room_key, "title": title, "room_vnum": state.get("room_vnum")}
            self.db.upsert_bootstrap_step("move_to_smithy", "done", reason=summary, detail=detail)
            return {"step": "move_to_smithy", "status": "done", "summary": summary, "detail": detail}

        route = await self._navigate_to_vnum(1732, max_steps=12)
        lines = await self._look_room_lines()
        room_key, title, text, exits = self._current_room_info(lines)
        state = self.db.get_character_state()
        arrived = bool(route.get("arrived")) and (
            int(state.get("room_vnum") or 0) == 1732
            or self.is_smithy_room_match(title, text, exits)
        )
        if not arrived:
            reason = f"smithy_cartobot_route_not_live_verified:{route.get('reason') or title}"
            self.db.upsert_bootstrap_step(
                "move_to_smithy", "failed", reason=reason,
                reply_text="\\n".join(lines)[:500], detail=route,
            )
            return {"step": "move_to_smithy", "status": "failed", "reason": reason}
        summary = f"Reached and live-verified Gurg's Smithy '{title}'."
        detail = {
            "room_key": room_key,
            "title": title,
            "room_vnum": state.get("room_vnum"),
            "route": route,
        }
        self.db.upsert_bootstrap_step(
            "move_to_smithy", "done", reason=summary,
            reply_text="\\n".join(lines)[:500], detail=detail,
        )
        return {"step": "move_to_smithy", "status": "done", "summary": summary, "detail": detail}

    @staticmethod
    def is_avatar_of_hilorex_room_match(title: str, text: str) -> bool:
        """Require the named Avatar room; generic Hilorex mentions are not enough."""
        hay = f"{title}\n{text}".lower()
        return "avatar of hilorex" in hay and "smithy" not in hay

    async def _step_return_to_avatar(self) -> dict[str, Any]:
        """After Gurg grants the weapon, verify the route back to the Avatar.

        The expected return path from the smithy is southwest to the renewable
        chest room, then southwest again to the Avatar. The following leveling
        plan uses the Avatar's observed upward/north exit and the live room graph
        to find the western mob rooms; it must not fight inside the sanctuary.
        """
        lines = await self._look_room_lines()
        r_key, title, text, exits = self._current_room_info(lines)

        if self._is_current_avatar_room(title, text):
            summary = f"Confirmed return to Avatar of Hilorex at '{title}'."
            self.db.upsert_bootstrap_step(
                "return_to_avatar",
                "done",
                reason=summary,
                reply_text=text[:400],
                detail={"room_key": r_key, "title": title, "room_vnum": self.db.get_character_state().get("room_vnum"), "avatar_confirmed": True, "path": []},
            )
            return {"step": "return_to_avatar", "status": "done", "summary": summary}

        path_taken: list[str] = []
        for expected_hop in ("chest", "avatar"):
            if self.is_smithy_room_match(title, text, exits):
                direction = "southwest"
                expected_room = "chest"
            elif self.is_chest_room_match(title, text, exits):
                direction = "southwest"
                expected_room = "avatar"
            else:
                reason = (
                    "return_to_avatar_route_mismatch:"
                    f"got='{title}', exits={sorted(exits)}"
                )
                self.db.upsert_bootstrap_step(
                    "return_to_avatar",
                    "failed",
                    reason=reason,
                    reply_text=text[:500],
                    detail={"path_taken": path_taken, "expected_next": expected_hop},
                )
                return {"step": "return_to_avatar", "status": "failed", "reason": reason}

            if exits and direction not in exits:
                reason = (
                    f"return_to_avatar_missing_{direction}_exit:"
                    f"room='{title}', exits={sorted(exits)}"
                )
                self.db.upsert_bootstrap_step(
                    "return_to_avatar",
                    "failed",
                    reason=reason,
                    reply_text=text[:500],
                    detail={"path_taken": path_taken, "expected_next": expected_room, "room_vnum": self.db.get_character_state().get("room_vnum")},
                )
                return {"step": "return_to_avatar", "status": "failed", "reason": reason}

            ok_move, moved_lines = await self._move_and_capture(direction)
            path_taken.append(direction)
            r_key, title, text, exits = self._current_room_info(moved_lines)
            if not title and not moved_lines:
                moved_lines = await self._look_room_lines()
                r_key, title, text, exits = self._current_room_info(moved_lines)

            if not ok_move:
                reason = (
                    f"return_to_avatar_move_failed:{direction}:"
                    f"got='{title}', exits={sorted(exits)}"
                )
                self.db.upsert_bootstrap_step(
                    "return_to_avatar",
                    "failed",
                    reason=reason,
                    reply_text="\n".join(moved_lines)[:500],
                    detail={"path_taken": path_taken, "expected_next": expected_room, "room_vnum": self.db.get_character_state().get("room_vnum")},
                )
                return {"step": "return_to_avatar", "status": "failed", "reason": reason}

            if expected_room == "chest" and not self.is_chest_room_match(title, text, exits):
                reason = f"return_to_avatar_expected_chest_after_southwest:got='{title}'"
                self.db.upsert_bootstrap_step(
                    "return_to_avatar",
                    "failed",
                    reason=reason,
                    reply_text="\n".join(moved_lines)[:500],
                    detail={"path_taken": path_taken, "room_vnum": self.db.get_character_state().get("room_vnum")},
                )
                return {"step": "return_to_avatar", "status": "failed", "reason": reason}
            if expected_room == "avatar" and not self._is_current_avatar_room(title, text):
                reason = f"return_to_avatar_expected_avatar_after_southwest:got='{title}'"
                self.db.upsert_bootstrap_step(
                    "return_to_avatar",
                    "failed",
                    reason=reason,
                    reply_text="\n".join(moved_lines)[:500],
                    detail={"path_taken": path_taken, "room_vnum": self.db.get_character_state().get("room_vnum")},
                )
                return {"step": "return_to_avatar", "status": "failed", "reason": reason}
            if self._is_current_avatar_room(title, text):
                break

        summary = f"Returned to Avatar of Hilorex via {' -> '.join(path_taken)}."
        self.db.upsert_bootstrap_step(
            "return_to_avatar",
            "done",
            reason=summary,
            reply_text=text[:500],
            detail={"room_key": r_key, "title": title, "room_vnum": self.db.get_character_state().get("room_vnum"), "avatar_confirmed": True, "path": path_taken, "exits": sorted(exits)},
        )
        return {
            "step": "return_to_avatar",
            "status": "done",
            "summary": summary,
            "detail": {"room_key": r_key, "title": title, "room_vnum": self.db.get_character_state().get("room_vnum"), "avatar_confirmed": True, "path": path_taken, "exits": sorted(exits)},
        }

    async def _step_starter_hunting_route(self) -> dict[str, Any]:
        """Move from Hideout #1716 up to Hidden Tunnel #1713, then west to #1605."""
        lines = await self._look_room_lines()
        room_key, title, text, exits = self._current_room_info(lines)
        state = self.db.get_character_state()
        if not self._is_current_avatar_room(title, text):
            reason = f"starter_hunting_route_not_at_hideout_1716:room={state.get('room_vnum')}:{title}"
            self.db.upsert_bootstrap_step(
                "starter_hunting_route", "failed", reason=reason,
                reply_text="\\n".join(lines)[:500],
            )
            return {"step": "starter_hunting_route", "status": "failed", "reason": reason}
        if exits and "up" not in exits:
            reason = f"hideout_1716_missing_up_exit:exits={sorted(exits)}"
            self.db.upsert_bootstrap_step(
                "starter_hunting_route", "failed", reason=reason,
                reply_text="\\n".join(lines)[:500],
            )
            return {"step": "starter_hunting_route", "status": "failed", "reason": reason}

        ok_up, up_lines = await self._move_and_capture("up")
        _, up_title, up_text, up_exits = self._current_room_info(up_lines)
        up_state = self.db.get_character_state()
        up_vnum = int(up_state.get("room_vnum") or 0)
        if not ok_up or not (
            up_vnum == 1713
            or "hidden tunnel" in f"{up_title}\\n{up_text}".lower()
        ):
            reason = f"up_from_1716_not_live_verified_at_1713:room={up_vnum}:{up_title}"
            self.db.upsert_bootstrap_step(
                "starter_hunting_route", "failed", reason=reason,
                reply_text="\\n".join(up_lines)[:500],
                detail={"path": ["up"], "room_vnum": up_vnum},
            )
            return {"step": "starter_hunting_route", "status": "failed", "reason": reason}
        if up_exits and "west" not in up_exits:
            reason = f"hidden_tunnel_1713_missing_west_exit:exits={sorted(up_exits)}"
            self.db.upsert_bootstrap_step(
                "starter_hunting_route", "failed", reason=reason,
                reply_text="\\n".join(up_lines)[:500],
                detail={"path": ["up"], "room_vnum": up_vnum},
            )
            return {"step": "starter_hunting_route", "status": "failed", "reason": reason}

        ok_west, west_lines = await self._move_and_capture("west")
        west_key, west_title, west_text, _ = self._current_room_info(west_lines)
        west_state = self.db.get_character_state()
        west_vnum = int(west_state.get("room_vnum") or 0)
        west_named = "southeast outer courtyard" in f"{west_title}\\n{west_text}".lower()
        if not ok_west or not (west_vnum == 1605 or west_named):
            reason = f"west_from_1713_not_live_verified_at_1605:room={west_vnum}:{west_title}"
            self.db.upsert_bootstrap_step(
                "starter_hunting_route", "failed", reason=reason,
                reply_text="\\n".join(west_lines)[:500],
                detail={"path": ["up", "west"], "room_vnum": west_vnum},
            )
            return {"step": "starter_hunting_route", "status": "failed", "reason": reason}

        detail = {
            "path": ["up", "west"],
            "room_vnums": [1713, 1605],
            "avatar_room_vnum": state.get("room_vnum"),
            "room_key": west_key,
            "title": west_title or west_state.get("room_title"),
            "room_vnum": west_vnum or west_state.get("room_vnum"),
            "live_verified": True,
        }
        summary = "Verified Underground Hideout #1716 -> up Hidden Tunnel #1713 -> west Southeast Outer Courtyard #1605."
        self.db.upsert_bootstrap_step(
            "starter_hunting_route", "done", reason=summary,
            reply_text="\\n".join(up_lines + west_lines)[:700], detail=detail,
        )
        return {"step": "starter_hunting_route", "status": "done", "summary": summary, "detail": detail}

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

    async def _step_starter_smithy(self) -> dict[str, Any]:
        r_key, title, text, exits = self._current_room_info()
        if not self.is_smithy_room_match(title, text, exits):
            lines = await self._look_room_lines()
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

        # Capture inventory baseline BEFORE talking to Gurg
        before_counts: Counter[str] = Counter()
        try:
            ires0 = await self.gate.send("inventory", cooldown_key="bootstrap:smithy:inv_before", respect_cooldown=False)
            if ires0.outcome == "ok" and ires0.lines:
                snap0 = self.equipment.parse_inventory_output(ires0.lines)
                before_counts = Counter(it["name"] for it in snap0.items)
        except FailedActionError:
            pass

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

            # Judge success STRICTLY by inventory change
            try:
                ires1 = await self.gate.send(
                    "inventory",
                    cooldown_key=f"bootstrap:smithy:inv_after:{attempt}",
                    respect_cooldown=False,
                )
                if ires1.outcome == "ok" and ires1.lines:
                    snap1 = self.equipment.parse_inventory_output(ires1.lines)
                    after_counts = Counter(it["name"] for it in snap1.items)
                    delta = after_counts - before_counts
                    if delta:
                        gained_weapon = self._select_weapon_from_delta(delta)
                        if gained_weapon:
                            break
            except FailedActionError:
                pass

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

                    try:
                        ires2 = await self.gate.send(
                            "inventory",
                            cooldown_key=f"bootstrap:smithy:inv_followup:{attempt}",
                            respect_cooldown=False,
                        )
                        if ires2.outcome == "ok" and ires2.lines:
                            snap2 = self.equipment.parse_inventory_output(ires2.lines)
                            after_counts2 = Counter(it["name"] for it in snap2.items)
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
                            self.db.mark_npc_instruction_outcome(
                                npc=npc_name,
                                phrase=phrase,
                                context="starter_flow",
                                used=True,
                                outcome="no_inventory_change",
                            )
                    except FailedActionError:
                        pass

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

        # Inspect weapon for type before checking `help` for skill
        try:
            exres = await self.gate.send(f"examine {cands[0]}", cooldown_key=f"bootstrap:smithy:exam:{cands[0]}", respect_cooldown=False)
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
            self.db.enqueue_identify_item(item_key, gained_weapon, cands[0], source="Gurg")
        if wielded:
            self.db.upsert_equipped_gear(
                slot="wield",
                item_key=item_key,
                item_name=gained_weapon,
                keyword=cands[0],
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
        route_row = self.db.get_bootstrap_step("starter_hunting_route")
        current_level = int(self.db.get_character_state().get("level") or 0)
        if route_row and str(route_row.get("status") or "").lower() == "done" and 1 <= current_level <= 5:
            reason = "deferred_until_after_level_5_to_prioritize_safe_first_hunts"
            self.db.upsert_bootstrap_step("practice_skills", "skipped", reason=reason)
            return {"step": "practice_skills", "status": "skipped", "reason": reason}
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
