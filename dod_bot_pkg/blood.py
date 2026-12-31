"""Blood Management for Vampires and Demons in Dawn of Demise (Python 3.10+ stdlib only).

Verified & seeded facts:
- From `help taedium vitae`: syntax `Taedium <victim>`; sucks life, replenishes some bp and hp,
  moderate damage, upgrade on `feed`, ONLY usable to INITIATE combat (never while already fighting).
- Vampires unlock `feed` at Lv 3 and `taedium vitae` at Lv 55.
- Demon blood skills must be verified from the `skills` table and `help feed` / `help taedium` /
  `help absorb` before sending.
- NEVER send the user's Mudlet alias `tae`.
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
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import find_shortest_path
from dod_bot_pkg.parser import StreamParser, strip_ansi
from dod_bot_pkg.survival import SurvivalPlanner

logger = logging.getLogger("dod_blood")

FORBIDDEN_BLOOD_ALIASES = frozenset({"tae"})

BLOOD_SUCK_MSG_RE = re.compile(
    r"(?:You manage to suck a little life out of your victim\.|"
    r"You sink your fangs into .+? and drink|"
    r"You drain the lifeforce from .+?|"
    r"You absorb .+? essence)",
    re.IGNORECASE,
)

COMBAT_REFUSAL_RE = re.compile(
    r"(?:already fighting|only.*initiate|cannot.*while fighting|can't.*while fighting|"
    r"you are in combat|not while fighting|while fighting)",
    re.IGNORECASE,
)

INITIATE_ONLY_HELP_RE = re.compile(
    r"(?:only.*initiat|initiat.*combat|not.*while.*fighting|cannot.*while.*fighting)",
    re.IGNORECASE,
)

SHOPKEEPER_NAME_RE = re.compile(
    r"\b(?:shopkeeper|merchant|grocer|armourer|armorer|weaponsmith|blacksmith|smith|"
    r"bakery|baker|tavernkeeper|innkeeper|bartender|vendor|apothecary|jeweler|healer|"
    r"banker|teller|keeper|dobbins)\b",
    re.IGNORECASE,
)
GUARD_NAME_RE = re.compile(
    r"\b(?:guard|cityguard|watchman|sentry|sentinel|patrolman|constable|"
    r"warden|peacekeeper|gatekeeper|captain of the guard)\b",
    re.IGNORECASE,
)
QUEST_GIVER_NAME_RE = re.compile(
    r"\b(?:clerk|questmaster|quest\s+giver|taskmaster|herald|envoy)\b",
    re.IGNORECASE,
)

SAFE_CONSIDER_LABELS = (
    "no match",
    "a breeze",
    "pushover",
    "much weaker",
    "weaker than you",
    "could kill them with your eyes closed",
    "you could kill",
    "perfect match",
)
UNSAFE_CONSIDER_LABELS = (
    "deadly",
    "suicide",
    "mad!",
    "way too strong",
    "much stronger",
    "tough",
    "you would need",
    "even",
    "would be wise",
    "chance",
)


@dataclass
class BloodConfig:
    low_bp_pct: float = 0.40
    target_bp_pct: float = 0.80
    safety_buffer: int = 15
    max_chain_mobs: int = 3
    report_path: str = "docs/blood_report.txt"


class BloodManager:
    """Autonomous Vampire/Demon blood management integrated with CommandGate & SQLite."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        survival: SurvivalPlanner,
        *,
        config: Optional[BloodConfig] = None,
        clock: Optional[Callable[[], float]] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.survival = survival
        self.config = config or BloodConfig(safety_buffer=survival.bp_safety_buffer)
        self._clock = clock or time.monotonic
        self.knowledge = knowledge
        self.world_intel = world_intel
        self.parser = StreamParser()
        self._taedium_refused_in_combat: bool = False

    # ------------------------------------------------------------------
    # Safety: NEVER send Mudlet alias `tae`
    # ------------------------------------------------------------------
    @staticmethod
    def is_forbidden_command(cmd: str) -> bool:
        tokens = cmd.strip().lower().split()
        if not tokens:
            return False
        return tokens[0] in FORBIDDEN_BLOOD_ALIASES

    @classmethod
    def sanitize_command(cls, cmd: str) -> str:
        clean = cmd.strip()
        if cls.is_forbidden_command(clean):
            raise ValueError(f"Forbidden Mudlet blood alias '{clean}' must never be sent.")
        return clean

    # ------------------------------------------------------------------
    # Thresholds & Hard Safety Buffer
    # ------------------------------------------------------------------
    def uses_blood(self) -> bool:
        return self.survival.uses_blood_points()

    def get_bp_status(self) -> dict[str, Any]:
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        bp_max = st.get("resource_max")
        cur_i = int(bp_cur) if bp_cur is not None else None
        max_i = int(bp_max) if bp_max is not None and int(bp_max) > 0 else None
        buf = int(self.config.safety_buffer)
        low_bp = (
            max(buf + 1, int(max_i * self.config.low_bp_pct))
            if max_i is not None
            else (buf + 10)
        )
        target_bp = (
            max(low_bp + 1, int(max_i * self.config.target_bp_pct))
            if max_i is not None
            else (buf + 40)
        )
        return {
            "uses_blood": self.uses_blood(),
            "bp_cur": cur_i,
            "bp_max": max_i,
            "low_bp": low_bp,
            "target_bp": target_bp,
            "safety_buffer": buf,
            "is_low": bool(self.uses_blood() and cur_i is not None and cur_i <= low_bp),
            "at_target": bool(not self.uses_blood() or (cur_i is not None and cur_i >= target_bp)),
            "below_buffer": bool(self.uses_blood() and cur_i is not None and cur_i <= buf),
        }

    def is_low_bp(self) -> bool:
        return bool(self.get_bp_status()["is_low"])

    def has_boss_bp(self) -> bool:
        """Rule: NEVER start a boss fight unless bp >= target_bp (80% of max)."""
        if not self.uses_blood():
            return True
        st_info = self.get_bp_status()
        bp_cur = st_info["bp_cur"]
        if bp_cur is None:
            return False
        return int(bp_cur) >= int(st_info["target_bp"])

    def is_bp_below_buffer(self, min_action_cost: int = 0) -> bool:
        if not self.uses_blood():
            return False
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        if bp_cur is None:
            return True
        return int(bp_cur) < (int(self.config.safety_buffer) + max(0, int(min_action_cost)))

    def can_cast_bp_action(self, cost: int, *, is_blood_gain_skill: bool = False) -> tuple[bool, str]:
        """Hard safety buffer for every bp-costing action: bp >= cost + buffer."""
        if not self.uses_blood():
            return True, "not_bp_user"
        if is_blood_gain_skill:
            return True, "blood_gain_allowed"
        if self.is_low_bp() and int(cost) > 0:
            return False, "low_bp_mode_blocks_bp_spells"
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        if bp_cur is None:
            return False, "bp_unknown"
        req = int(cost) + int(self.config.safety_buffer)
        if int(bp_cur) < req:
            self.db.record_blood_stat(
                skill="buffer_guard",
                mob="none",
                bp_gain=0,
                area=st.get("room_area"),
                room_key=st.get("room_key"),
                bp_before=int(bp_cur),
                bp_after=int(bp_cur),
                incident_flag=True,
                notes=f"Blocked bp action cost={cost}: bp={bp_cur} < {req}",
            )
            return False, f"bp_below_cost_plus_buffer:{bp_cur}<{req}"
        return True, "ok"

    def should_flee_low_bp_with_burst(
        self,
        *,
        fight_max_burst: int = 0,
        has_combat_skill: Optional[bool] = None,
    ) -> tuple[bool, Optional[str]]:
        if not self.uses_blood():
            return False, None
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        hp_cur = int(st.get("hp_cur") or 0)
        if bp_cur is None:
            return False, None
        bp_i = int(bp_cur)
        if bp_i <= 5:
            return True, f"bp_dangerously_near_zero_{bp_i}"
        if bp_i <= int(self.config.safety_buffer):
            if fight_max_burst > 0 and hp_cur <= int(fight_max_burst * 2.5):
                return True, f"bp_falling_{bp_i}_with_burst_{fight_max_burst}"
            if has_combat_skill is False:
                return True, f"bp_at_or_below_buffer_no_refill_{bp_i}"
        return False, None

    # ------------------------------------------------------------------
    # Help Verification & Class Blood Skill Discovery
    # ------------------------------------------------------------------
    async def ensure_blood_helps_read(self, class_name: Optional[str] = None) -> dict[str, Optional[str]]:
        st = self.db.get_character_state()
        cls = class_name or st.get("class_name")
        topics: list[str] = []
        if cls:
            lvl = int(st.get("level") or 100)
            for sk in self.db.get_unlocked_skills(cls, lvl):
                n = sk["name"].strip().lower()
                if any(k in n for k in ("taedium", "feed", "absorb", "drain", "siphon")):
                    topics.append(sk["name"].strip())
        if not topics:
            for fallback in ("taedium vitae", "feed", "absorb"):
                if all(t.lower() != fallback for t in topics):
                    topics.append(fallback)

        results: dict[str, Optional[str]] = {}
        for topic in topics:
            body = self.db.get_help_topic_body(topic)
            if body is None and topic.lower() == "taedium vitae":
                body = self.db.get_help_topic_body("taedium")
            if body is None:
                cd_key = f"blood:help:{topic.lower()}"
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

    def _is_skill_initiate_only(self, skill_name: str) -> bool:
        low = skill_name.strip().lower()
        if "taedium" in low:
            return True
        body = (
            self.db.get_help_topic_body(low)
            or (self.db.get_help_topic_body("taedium vitae") if "taedium" in low else None)
            or ""
        )
        return bool(INITIATE_ONLY_HELP_RE.search(body))

    def get_available_blood_skills(
        self,
        *,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
    ) -> dict[str, Optional[str]]:
        """Resolve verified opening and mid-fight blood skills from `skills` table + help."""
        st = self.db.get_character_state()
        cls = class_name or st.get("class_name")
        lvl = int(level if level is not None else (st.get("level") or 1))
        unlocked_names: set[str] = set()
        char_name = st.get("char_name") or "Player"
        if cls:
            for sk in self.db.get_unlocked_skills(cls, lvl):
                sname = sk["name"].strip().lower()
                if self.db.character_has_usable_skill(cls, sname, lvl, char_name=char_name):
                    unlocked_names.add(sname)

        # Include verified character_skills practiced (>0%) directly from `practice`
        if cls:
            for cs in self.db.get_character_skills(char_name, cls):
                sname = cs["skill_name"].strip().lower()
                if int(cs.get("current_pct") or 0) > 0 and self.db.character_has_usable_skill(
                    cls, sname, lvl, char_name=char_name
                ):
                    unlocked_names.add(sname)

        has_taedium = any("taedium" in n for n in unlocked_names)
        has_feed = "feed" in unlocked_names
        has_absorb = "absorb" in unlocked_names
        has_drain = "drain" in unlocked_names or "energy drain" in unlocked_names
        has_siphon = "siphon" in unlocked_names

        # Learned refill commands from survival logs/help
        learned_cmds = self.survival.get_preferred_bp_refill_commands(cls)

        initiate_skill: Optional[str] = None
        if has_taedium and not self._taedium_refused_in_combat:
            initiate_skill = "taedium"
        elif has_feed:
            initiate_skill = "feed"
        elif has_absorb:
            initiate_skill = "absorb"
        elif has_drain:
            initiate_skill = "drain"
        elif has_siphon:
            initiate_skill = "siphon"
        elif learned_cmds:
            for c in learned_cmds:
                if not self.is_forbidden_command(c):
                    initiate_skill = c
                    break

        # Mid-fight skill MUST NEVER be taedium / tae
        combat_skill: Optional[str] = None
        for cand_cond, cmd_name in (
            (has_feed, "feed"),
            (has_absorb, "absorb"),
            (has_drain, "drain"),
            (has_siphon, "siphon"),
        ):
            if cand_cond and not self._is_skill_initiate_only(cmd_name):
                combat_skill = cmd_name
                break
        if combat_skill is None and learned_cmds:
            for c in learned_cmds:
                if "taedium" not in c.lower() and not self.is_forbidden_command(c):
                    combat_skill = c
                    break

        return {
            "initiate": initiate_skill,
            "combat": combat_skill,
        }

    def build_blood_command(self, skill_cmd: str, target_kw: Optional[str], *, in_combat: bool) -> Optional[str]:
        clean_skill = skill_cmd.strip().lower()
        if not clean_skill or self.is_forbidden_command(clean_skill):
            return None
        if in_combat and ("taedium" in clean_skill or self._is_skill_initiate_only(clean_skill)):
            return None
        if "taedium" in clean_skill:
            clean_skill = "taedium"
        cmd = f"{clean_skill} {target_kw}".strip() if target_kw else clean_skill
        return self.sanitize_command(cmd)

    # ------------------------------------------------------------------
    # Safe Weak Mob Selection & Nearest Area Routing
    # ------------------------------------------------------------------
    def _is_mob_alignment_safe(self, mob_align: Optional[str]) -> bool:
        ok_now, _ = self.survival.check_alignment_in_range()
        if not ok_now:
            return False
        if not mob_align:
            return True
        st = self.db.get_character_state()
        for scope_type, scope_name in (("class", st.get("class_name")), ("race", st.get("race"))):
            if not scope_name:
                continue
            row = self.db.conn.execute(
                """
                SELECT min_align, max_align FROM alignment_rules
                WHERE scope_type = ? AND LOWER(scope_name) = LOWER(?)
                """,
                (scope_type, scope_name),
            ).fetchone()
            if not row:
                continue
            lo, hi = row["min_align"], row["max_align"]
            m_low = mob_align.lower()
            if lo is not None and int(lo) >= 0 and any(w in m_low for w in ("good", "angelic", "saintly")):
                return False
            if hi is not None and int(hi) <= 0 and any(w in m_low for w in ("evil", "satanic", "demonic", "wicked")):
                return False
        return True

    def is_safe_weak_mob(
        self,
        mob_name: str,
        *,
        char_level: Optional[int] = None,
        is_player: bool = False,
        mob_level: Optional[int] = None,
        consider_text: Optional[str] = None,
        mob_alignment: Optional[str] = None,
    ) -> tuple[bool, str]:
        clean = mob_name.strip()
        if not clean:
            return False, "empty_name"
        if is_player:
            return False, "never_attack_player"
        if SHOPKEEPER_NAME_RE.search(clean):
            return False, "never_attack_shopkeeper"
        if GUARD_NAME_RE.search(clean):
            return False, "never_attack_guard"
        if QUEST_GIVER_NAME_RE.search(clean):
            return False, "never_attack_quest_giver"

        # DB checks for shopkeeper / quest giver / boss
        shop_hit = self.db.conn.execute(
            "SELECT 1 FROM shops WHERE LOWER(shopkeeper) = LOWER(?) LIMIT 1",
            (clean,),
        ).fetchone()
        if shop_hit:
            return False, "db_shopkeeper"

        qg_hit = self.db.conn.execute(
            "SELECT 1 FROM quest_givers WHERE LOWER(mob_name) = LOWER(?) LIMIT 1",
            (clean,),
        ).fetchone()
        if qg_hit:
            return False, "db_quest_giver"

        ds = self.db.get_mob_danger_stats(clean)
        if ds and ds.get("is_boss"):
            return False, "boss_mob"
        if ds and int(ds.get("deaths") or 0) > 0:
            return False, "previous_death_mob"

        st = self.db.get_character_state()
        lvl = int(char_level if char_level is not None else (st.get("level") or 1))
        mob_row = self.db.conn.execute(
            "SELECT mob_level, mob_alignment, consider_text FROM mobs WHERE LOWER(name) = LOWER(?)",
            (clean,),
        ).fetchone()
        eff_level = mob_level if mob_level is not None else (mob_row["mob_level"] if mob_row else None)
        eff_align = mob_alignment or (mob_row["mob_alignment"] if mob_row else None)
        eff_consider = consider_text or (mob_row["consider_text"] if mob_row else None)

        if not self._is_mob_alignment_safe(eff_align):
            return False, "alignment_unsafe"

        if eff_consider:
            c_low = eff_consider.lower()
            if any(u in c_low for u in UNSAFE_CONSIDER_LABELS):
                return False, f"unsafe_consider:{eff_consider}"

        if eff_level is not None:
            # Far below character level (safe weak target)
            max_weak_lvl = max(1, lvl - 10) if lvl >= 15 else max(1, lvl - 2)
            if int(eff_level) > max_weak_lvl:
                return False, f"mob_level_{eff_level}_too_close_to_{lvl}"
        else:
            # Unknown level: require safe consider evidence or prior safe blood_stats/victory
            safe_consider = bool(
                eff_consider and any(s in eff_consider.lower() for s in SAFE_CONSIDER_LABELS)
            )
            # A previous low-damage victory is usable only when recorded for
            # this active character+class. Global blood_stats gains are not
            # survivability evidence: another class may have generated them.
            prior_safe = any(
                str(row.get("mob_name") or "").strip().lower() == clean.lower()
                and str(row.get("result") or "").strip().lower() == "victory"
                and int(row.get("damage_taken") or 0) <= 25
                for row in self.db.get_combat_logs()
            )
            if not (safe_consider or prior_safe):
                return False, "level_and_consider_unverified"

        return True, "safe_weak"

    @staticmethod
    def keyword_from_mob(mob_name: str) -> str:
        tokens = [
            t.strip(".,!?:;'\"")
            for t in mob_name.lower().split()
            if t.strip(".,!?:;'\"") not in {"a", "an", "the", "some", "young", "small"}
        ]
        return tokens[-1] if tokens else "mob"

    def select_safe_weak_mob_in_room(
        self,
        room_mobs: Optional[list[Any]] = None,
        *,
        exclude_mobs: Optional[set[str]] = None,
    ) -> Optional[dict[str, Any]]:
        st = self.db.get_character_state()
        char_level = int(st.get("level") or 1)
        candidates: list[Any] = list(room_mobs) if room_mobs is not None else []
        if not candidates and st.get("room_key"):
            room = self.db.get_room(str(st["room_key"]))
            if room and room.get("mobs_seen_json"):
                try:
                    candidates = json.loads(room["mobs_seen_json"])
                except Exception:
                    candidates = []

        bp_gains = {
            r["mob"].lower(): float(r["avg_bp_gain"] or 0.0)
            for r in self.db.get_best_blood_sources(limit=50)
        }
        recent_mobs = {
            r["mob"].lower()
            for r in self.db.get_blood_stats(limit=4)
            if r.get("mob")
        }
        excluded = {m.lower() for m in (exclude_mobs or set())}

        scored: list[tuple[float, dict[str, Any]]] = []
        for entry in candidates:
            if isinstance(entry, dict):
                name = str(entry.get("name") or "")
                is_player = bool(entry.get("is_player", False))
                m_lvl = entry.get("mob_level")
                cons = entry.get("consider")
                align = entry.get("alignment")
                kw = str(entry.get("keyword") or self.keyword_from_mob(name))
            else:
                name = str(entry)
                is_player = False
                m_lvl = None
                cons = None
                align = None
                kw = self.keyword_from_mob(name)
            if name.lower() in excluded:
                continue
            ok, _ = self.is_safe_weak_mob(
                name,
                char_level=char_level,
                is_player=is_player,
                mob_level=m_lvl,
                consider_text=cons,
                mob_alignment=align,
            )
            if not ok:
                continue
            avg_gain = bp_gains.get(name.lower(), 1.0)
            variety_bonus = 3.0 if name.lower() not in recent_mobs else 0.0
            scored.append((avg_gain + variety_bonus, {"mob_name": name, "keyword": kw, "avg_bp_gain": avg_gain}))

        if not scored:
            return None
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored[0][1]

    def find_nearest_weak_mob_area(
        self,
        from_room_key: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Find nearest reachable safe weak-mob room/area preferring highest bp_gain and variety."""
        st = self.db.get_character_state()
        origin = from_room_key or st.get("room_key")
        char_level = int(st.get("level") or 1)
        if not origin:
            return None

        bp_by_mob: dict[str, float] = {}
        for src in self.db.get_best_blood_sources(limit=60):
            bp_by_mob[src["mob"].lower()] = float(src["avg_bp_gain"] or 0.0)

        recent_areas = [r.get("area") for r in self.db.get_blood_stats(limit=3) if r.get("area")]
        last_area = recent_areas[0].lower() if len(recent_areas) >= 2 and all(a == recent_areas[0] for a in recent_areas) else None

        # Candidate spawns from mob_spawns, kill_history, and rooms.mobs_seen_json
        room_candidates: list[tuple[str, str, str]] = []
        spawn_rows = self.db.conn.execute(
            """
            SELECT ms.mob_name, ms.room_key, COALESCE(r.area, ms.area, 'Unknown Area') AS area
            FROM mob_spawns ms
            JOIN rooms r ON r.room_key = ms.room_key
            WHERE r.dangerous = 0
            """
        ).fetchall()
        for sr in spawn_rows:
            room_candidates.append((sr["mob_name"], sr["room_key"], sr["area"]))

        kh_rows = self.db.conn.execute(
            """
            SELECT kh.mob_name, kh.area, r.room_key, COUNT(*) AS kills_count
            FROM kill_history kh
            JOIN rooms r ON LOWER(r.area) = LOWER(kh.area)
            WHERE r.dangerous = 0
            GROUP BY kh.mob_name, kh.area, r.room_key
            ORDER BY kills_count DESC
            LIMIT 40
            """
        ).fetchall()
        for kr in kh_rows:
            room_candidates.append((kr["mob_name"], kr["room_key"], kr["area"]))

        best_score = -1e9
        best_choice: Optional[dict[str, Any]] = None
        seen_pairs: set[tuple[str, str]] = set()

        for mob_name, r_key, area in room_candidates:
            pair = (mob_name.lower(), r_key)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)

            ok, _ = self.is_safe_weak_mob(mob_name, char_level=char_level)
            if not ok:
                continue

            if r_key == origin:
                path: list[tuple[str, str]] = []
            else:
                found = find_shortest_path(self.db, origin, r_key, avoid_dangerous=True)
                if found is None:
                    continue
                path = found

            gain = bp_by_mob.get(mob_name.lower(), 5.0)
            variety = -2.5 if (last_area and area.lower() == last_area) else 1.5
            score = gain + variety - (len(path) * 0.4)
            if score > best_score:
                best_score = score
                best_choice = {
                    "mob_name": mob_name,
                    "keyword": self.keyword_from_mob(mob_name),
                    "room_key": r_key,
                    "area": area,
                    "path": path,
                    "steps": len(path),
                    "expected_bp_gain": gain,
                }
        return best_choice

    # ------------------------------------------------------------------
    # Output Parsing & Execution
    # ------------------------------------------------------------------
    def parse_blood_feedback(self, lines: list[str]) -> dict[str, Any]:
        suck_matched = False
        refused_in_combat = False
        bp_after: Optional[int] = None
        hp_after: Optional[int] = None

        for raw in lines:
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            if BLOOD_SUCK_MSG_RE.search(clean):
                suck_matched = True
            if COMBAT_REFUSAL_RE.search(clean):
                refused_in_combat = True
            pe = self.parser.try_parse_prompt(clean, raw)
            if pe is not None:
                d = pe.data
                hp_after = int(d["hp_cur"])
                if d.get("resource_type") == "bp":
                    bp_after = int(d["resource_cur"])
                elif "bp_cur" in d:
                    bp_after = int(d["bp_cur"])

        return {
            "suck_matched": suck_matched,
            "refused_in_combat": refused_in_combat,
            "bp_after": bp_after,
            "hp_after": hp_after,
        }

    async def execute_blood_skill(
        self,
        *,
        mob_name: str,
        target_kw: str,
        in_combat: bool = False,
        prefer_initiate: bool = True,
    ) -> dict[str, Any]:
        """Run appropriate blood skill via CommandGate, parse bp delta, and log blood_stats."""
        await self.ensure_blood_helps_read()
        skills = self.get_available_blood_skills()
        skill_cmd = (
            skills["initiate"]
            if (prefer_initiate and not in_combat and skills["initiate"])
            else skills["combat"]
        )
        if not skill_cmd:
            return {"ok": False, "reason": "no_legal_blood_skill_for_state", "in_combat": in_combat}

        cmd = self.build_blood_command(skill_cmd, target_kw, in_combat=in_combat)
        if not cmd:
            return {"ok": False, "reason": "blocked_taedium_or_alias_in_combat"}

        st_before = self.db.get_character_state()
        bp_before = st_before.get("resource_cur")
        hp_before = st_before.get("hp_cur")
        t_start = self._clock()
        cd_key = f"blood:{skill_cmd}:{target_kw}"

        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"ok": False, "reason": str(exc), "command": cmd}

        fb = self.parse_blood_feedback(res.lines)
        if fb["refused_in_combat"] or res.outcome != "ok":
            if "taedium" in skill_cmd:
                self._taedium_refused_in_combat = True
                self.gate.record_failure(cmd, res.lines[-1] if res.lines else "combat_refusal", cooldown_key=cd_key)
            return {
                "ok": False,
                "reason": "combat_refusal" if fb["refused_in_combat"] else (res.failure_reason or res.outcome),
                "command": cmd,
                "refused_in_combat": fb["refused_in_combat"],
            }

        # Read updated state after prompt parsing
        st_after = self.db.get_character_state()
        bp_after = fb["bp_after"] if fb["bp_after"] is not None else st_after.get("resource_cur")
        hp_after = fb["hp_after"] if fb["hp_after"] is not None else st_after.get("hp_cur")

        bp_gain = (
            max(0, int(bp_after) - int(bp_before))
            if (bp_after is not None and bp_before is not None)
            else 0
        )
        hp_gain = (
            max(0, int(hp_after) - int(hp_before))
            if (hp_after is not None and hp_before is not None)
            else 0
        )
        duration = max(0.0, self._clock() - t_start)
        near_buf = bool(
            bp_after is not None and int(bp_after) <= int(self.config.safety_buffer) + 5
        )
        self.db.record_blood_stat(
            skill=skill_cmd,
            mob=mob_name,
            bp_gain=bp_gain,
            area=st_after.get("room_area") or st_before.get("room_area"),
            room_key=st_after.get("room_key") or st_before.get("room_key"),
            bp_before=int(bp_before) if bp_before is not None else None,
            bp_after=int(bp_after) if bp_after is not None else None,
            hp_gain=hp_gain,
            duration_sec=duration,
            incident_flag=near_buf,
            notes="life_suck_confirmed" if fb["suck_matched"] else None,
        )
        return {
            "ok": True,
            "command": cmd,
            "skill": skill_cmd,
            "mob": mob_name,
            "bp_gain": bp_gain,
            "hp_gain": hp_gain,
            "suck_matched": fb["suck_matched"],
            "bp_after": bp_after,
        }

    async def run_bp_refill_cycle(
        self,
        *,
        mapper: Optional[Any] = None,
        combat: Optional[Any] = None,
        room_mobs: Optional[list[Any]] = None,
        max_mobs: Optional[int] = None,
    ) -> dict[str, Any]:
        """Refill blood points to target_bp (80%) on 1-3 safe weak mobs, travelling if needed."""
        await self.ensure_blood_helps_read()
        limit = int(max_mobs if max_mobs is not None else self.config.max_chain_mobs)
        chained_mobs: list[str] = []
        excluded: set[str] = set()
        total_bp_gain = 0
        traveled_to: Optional[str] = None

        for _ in range(max(1, limit)):
            status = self.get_bp_status()
            if status["at_target"]:
                break

            st = self.db.get_character_state()
            in_combat = bool(st.get("in_combat")) or (
                combat is not None and getattr(combat, "active_fight", None) is not None
            )

            mob_choice = self.select_safe_weak_mob_in_room(room_mobs=room_mobs, exclude_mobs=excluded)
            if mob_choice is None and not in_combat:
                area_dest = self.find_nearest_weak_mob_area(st.get("room_key"))
                if area_dest is None:
                    break
                if area_dest["steps"] > 0 and mapper is not None:
                    for direction, next_key in area_dest["path"]:
                        ok_m, _ = await mapper.step_move(direction, expected_to_key=next_key)
                        if not ok_m:
                            return {
                                "refilled": total_bp_gain > 0,
                                "total_bp_gain": total_bp_gain,
                                "chained_mobs": chained_mobs,
                                "traveled_to": traveled_to,
                                "reason": "travel_failed",
                            }
                    traveled_to = area_dest["area"]
                mob_choice = {
                    "mob_name": area_dest["mob_name"],
                    "keyword": area_dest["keyword"],
                }

            if mob_choice is None:
                break

            excluded.add(mob_choice["mob_name"])
            exec_res = await self.execute_blood_skill(
                mob_name=mob_choice["mob_name"],
                target_kw=mob_choice["keyword"],
                in_combat=in_combat,
                prefer_initiate=not in_combat,
            )
            if exec_res.get("ok"):
                chained_mobs.append(mob_choice["mob_name"])
                total_bp_gain += int(exec_res.get("bp_gain") or 0)
            else:
                break

        self.write_blood_report(self.config.report_path)
        return {
            "refilled": total_bp_gain > 0 or self.get_bp_status()["at_target"],
            "total_bp_gain": total_bp_gain,
            "chained_mobs": chained_mobs,
            "traveled_to": traveled_to,
            "bp_status": self.get_bp_status(),
        }

    # ------------------------------------------------------------------
    # Report (`blood_report.txt`)
    # ------------------------------------------------------------------
    def write_blood_report(self, path: Optional[str] = None) -> str:
        target = Path(path or self.config.report_path)
        target.parent.mkdir(parents=True, exist_ok=True)

        sources = self.db.get_best_blood_sources(limit=30)
        incidents = self.db.get_blood_near_buffer_incidents(limit=25)
        blood_rows = self.db.get_blood_stats(limit=10000)
        skill_totals: dict[str, list[int]] = {}
        for row in blood_rows:
            skill = str(row.get("skill") or "").strip().lower()
            if not skill or skill == "buffer_guard":
                continue
            vals = skill_totals.setdefault(skill, [])
            vals.append(int(row.get("bp_gain") or 0))
        skill_rows = [
            {"skill": skill, "samples": len(vals), "avg_gain": sum(vals) / len(vals), "max_gain": max(vals)}
            for skill, vals in skill_totals.items() if vals
        ]
        skill_rows.sort(key=lambda row: (-float(row["avg_gain"]), -int(row["samples"])))

        lines: list[str] = [
            "Dawn of Demise — Blood Management Report",
            "=" * 48,
            "",
            "1. BP Gain Per Skill:",
        ]
        if not skill_rows:
            lines.append("  (no blood skill samples recorded yet)")
        else:
            for r in skill_rows:
                lines.append(
                    f"  - {r['skill']}: avg={float(r['avg_gain'] or 0.0):.1f} bp | "
                    f"max={int(r['max_gain'] or 0)} bp | samples={int(r['samples'])}"
                )

        lines.extend(["", "2. Best Blood-Farming Mobs & Areas:"])
        if not sources:
            lines.append("  (no mob blood samples recorded yet)")
        else:
            for s in sources:
                if s["skill"] == "buffer_guard":
                    continue
                lines.append(
                    f"  - {s['mob']} @ {s['area']} ({s['skill']}): "
                    f"avg={float(s['avg_bp_gain'] or 0.0):.1f} bp | "
                    f"max={int(s['max_bp_gain'] or 0)} bp | n={int(s['samples'])}"
                )

        lines.extend(["", "3. Near-Buffer Incidents:"])
        if not incidents:
            lines.append("  (none recorded)")
        else:
            for inc in incidents:
                lines.append(
                    f"  - [{inc['time']}] {inc['skill']} on {inc['mob']}: "
                    f"bp={inc['bp_after']} | {inc['notes'] or 'near buffer'}"
                )

        content = "\n".join(lines) + "\n"
        target.write_text(content, encoding="utf-8")
        return content
