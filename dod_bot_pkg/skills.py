"""Autonomous Skill Training & Combat Rotation Planner for Dawn of Demise (Python 3.10+ stdlib only).

Part A:
1. Reads `help practice` first; discovers the class trainer dynamically from
   help text + mapped rooms/mobs (never hardcodes a location), travels via
   verified shortest paths, runs `practice`, tracks practice points, and spends
   points in strict order: survival/recovery -> combat-critical -> utility,
   up to each skill's adept percent.
2. Builds a per-class combat rotation from `combat_logs` & `skill_performance`,
   preferring best damage per resource used, pre-fight buffs, and heals when needed.
   Enforces Vampire/Demon `bp` safety buffer so no chosen action breaches the buffer.
   Re-plans automatically when a better skill unlocks.
3. Updates skill priorities after every fight using time to kill, resource waste,
   and XP gained (including repeat-kill XP penalty detection).
4. Logs any unrecognized output lines to `unknown_lines`.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from dod_bot_pkg.combat import CombatActionSpec
from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase, split_class_names
from dod_bot_pkg.mapper import find_shortest_path
from dod_bot_pkg.parser import parse_slist_block, strip_ansi
from dod_bot_pkg.survival import SurvivalPlanner

logger = logging.getLogger("dod_skills")

# Skill classification sets (grounded in SMAUG/DoD slist & help categories)
SURVIVAL_RECOVERY_SKILLS = frozenset(
    {
        "create food",
        "create water",
        "create spring",
        "word of recall",
        "recall",
        "astral walk",
        "portal",
        "gate",
        "cure light",
        "cure serious",
        "cure critical",
        "heal",
        "refresh",
        "restoration",
        "regenerate",
        "cure poison",
        "cure blindness",
        "remove curse",
        "sanctuary",
        "absorb",
        "feed",
        "drain",
        "siphon",
        "bloodlet",
        "search",
        "detect hidden",
        "detect traps",
        "meditate",
        "trance",
    }
)

PRE_COMBAT_BUFF_SKILLS = frozenset(
    {
        "armor",
        "bless",
        "shield",
        "stone skin",
        "sanctuary",
        "giant strength",
        "frenzy",
        "haste",
        "fly",
        "fireshield",
        "iceshield",
        "shockshield",
        "detect invis",
        "detect hidden",
        "true sight",
        "shadowform",
        "demon skin",
        "dark aura",
    }
)

HEAL_RECOVERY_SKILLS = frozenset(
    {
        "heal",
        "cure critical",
        "cure serious",
        "cure light",
        "refresh",
        "restoration",
        "regenerate",
    }
)

COMBAT_CRITICAL_SKILLS = frozenset(
    {
        "second attack",
        "third attack",
        "fourth attack",
        "fifth attack",
        "dual wield",
        "enhanced damage",
        "dodge",
        "parry",
        "shield block",
        "grip",
        "disarm",
        "bash",
        "kick",
        "pummel",
        "backstab",
        "circle",
        "trip",
        "gouge",
        "stun",
        "berserk",
        "charge",
        "rescue",
        "magic missile",
        "chill touch",
        "burning hands",
        "shocking grasp",
        "colour spray",
        "color spray",
        "lightning bolt",
        "fireball",
        "acid blast",
        "flamestrike",
        "harm",
        "cause light",
        "cause serious",
        "cause critical",
        "energy drain",
        "dispel evil",
        "dispel good",
        "dispel magic",
        "apocalypse",
        "hellfire",
        "mind thrust",
        "psychic crush",
        "psionic blast",
        "ego whip",
        "bloodburn",
        "smite",
        "slash",
        "pierce",
        "bludgeon",
        "whip",
        "claw",
        "pugilism",
        "talonous arms",
    }
    | PRE_COMBAT_BUFF_SKILLS
)

PRIORITY_ORDER = {"survival": 0, "combat": 1, "utility": 2}

# Cartobot dodbot.py constants verified against Dawn of Demise mechanics:
# - Tongues cannot be practiced at guildmaster trainers (`NO_PRACTICE`)
# - Guild trainers cap practice around 20% of adept (PRACTICE_CAP = 17 for 85% skills)
NO_PRACTICE: frozenset[str] = frozenset(
    {
        "common",
        "drow",
        "dwarven",
        "elvish",
        "gith",
        "goblin",
        "halfling",
        "ogre",
        "orcish",
        "pixie",
    }
)
PRACTICE_CAP: int = 17

CLASS_TRAIN_PRIORITY: dict[str, tuple[str, ...]] = {
    "mage": ("int", "con", "wis", "mana", "hp"),
    "psionicist": ("con", "int", "wis", "psi", "mana", "hp"),
    "necromancer": ("int", "con", "wis", "mana", "hp"),
    "augurer": ("wis", "int", "con", "mana", "hp"),
    "nephandi": ("int", "con", "wis", "mana", "hp"),
    "cleric": ("wis", "con", "int", "mana", "hp"),
    "druid": ("wis", "con", "int", "mana", "hp"),
    "angel": ("wis", "str", "con", "mana", "hp"),
    "warrior": ("str", "con", "dex", "hp"),
    "paladin": ("str", "con", "wis", "dex", "hp"),
    "barbarian": ("str", "con", "dex", "hp"),
    "knight": ("str", "con", "dex", "wis", "hp"),
    "thief": ("dex", "str", "con", "hp"),
    "assassin": ("dex", "str", "con", "hp"),
    "ranger": ("str", "con", "dex", "wis", "hp"),
    "vampire": ("dex", "str", "con", "hp"),
    "demon": ("wis", "str", "con", "dex", "hp"),
}

TRAIN_STAT_ALIASES: dict[str, str] = {
    "str": "str",
    "strength": "str",
    "int": "int",
    "intelligence": "int",
    "wis": "wis",
    "wisdom": "wis",
    "dex": "dex",
    "dexterity": "dex",
    "con": "con",
    "constitution": "con",
    "cha": "cha",
    "charisma": "cha",
    "lck": "lck",
    "luck": "lck",
    "hp": "hp",
    "hitpoints": "hp",
    "hit": "hp",
    "mana": "mana",
    "psi": "psi",
}

TRAIN_STAT_STATE_COL: dict[str, str] = {
    "str": "strength",
    "int": "intelligence",
    "wis": "wisdom",
    "dex": "dexterity",
    "con": "constitution",
    "cha": "charisma",
    "lck": "luck",
    "hp": "hp_max",
    "mana": "resource_max",
    "psi": "resource_max",
}

VERIFIED_COMBAT_TACTICAL_SKILLS = frozenset(
    {"backstab", "circle", "bash", "trip", "disarm", "gouge", "kick", "pummel"}
)
EXCLUDED_MOB_ROTATION_SKILLS = frozenset(
    {"rescue", "steal", "hide", "sneak", "pick lock", "peek", "track", "hunt"}
)
PIERCE_WEAPON_TYPES = frozenset({"pierce", "dagger", "dirk", "stiletto", "knife"})

PRACTICE_LEFT_RE = re.compile(
    r"(?:you have|practice sessions(?: left)?[: ]+)\s*(\d+)\s*(?:practice|sessions?|left)?",
    re.IGNORECASE,
)
PRACTICE_PAIR_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9' -]{1,26}?)\s+\(?(\d{1,3})%\)?"
)
PRACTICE_GAIN_RE = re.compile(
    r"^You practice ([^.!]+?)(?:[.!]?\s*\((\d+)%\))?[.!]?$", re.IGNORECASE | re.MULTILINE
)
PRACTICE_NO_TRAINER_RE = re.compile(
    r"you can't do that here|you cannot do that here|you can't practice here|you cannot practice here|"
    r"must be at (?:a|your) (?:trainer|guildmaster|master)|need a (?:trainer|guildmaster|master)|"
    r"no (?:trainer|guildmaster|practice master) here|no one here to practice|nobody here to practice|"
    r"find (?:a|your) (?:trainer|guildmaster|master)",
    re.IGNORECASE,
)
PRACTICE_FAILED_RE = re.compile(
    r"you don't know|you do not know|haven't learned|have not learned|"
    r"cannot learn that|can't learn that|not high enough level|wait until (?:you are )?level|"
    r"practice what\?|that is not a skill|you cannot practice that|you can't practice that|"
    r"wrong class|not of your class|you must attain level|invalid command|what\?|huh\?",
    re.IGNORECASE,
)
PRACTICE_TRAINER_CAP_RE = re.compile(
    r"cannot learn any more from (?:a|your) teacher|must practice .* on your own|"
    r"already (?:quite )?adept|can't teach you any more|trainer cannot teach|"
    r"i've taught you everything i can|you'll have to practice (?:it|that|them) on your own|"
    r"practice it on your own",
    re.IGNORECASE,
)
PRACTICE_ADEPT_MSG_RE = re.compile(
    r"already learned|learned as much|adept at|cannot learn any more|at your maximum",
    re.IGNORECASE,
)
PRACTICE_NO_SESSIONS_RE = re.compile(
    r"no practice (?:sessions?|points?)|don't have enough practice|do not have enough practice|"
    r"zero practice|not enough practice|\b0 practice (?:sessions?|points?)\b",
    re.IGNORECASE,
)
TRAIN_LEFT_RE = re.compile(
    r"(?:you have|training sessions(?: left)?[: ]+)\s*(\d+)\s*(?:training|train|sessions?|left)?",
    re.IGNORECASE,
)
TRAIN_NO_SESSIONS_RE = re.compile(
    r"no training sessions|don't have enough training|zero training|enough training sessions",
    re.IGNORECASE,
)
TRAIN_MAXED_RE = re.compile(
    r"already at (?:your )?maximum|cannot increase|cannot train .* further|already maxed|is already \d+",
    re.IGNORECASE,
)
TRAIN_GAIN_RE = re.compile(
    r"(?:your\s+([A-Za-z]+)\s+(?:increases|goes up)|you train\s+(?:your\s+)?([A-Za-z]+))",
    re.IGNORECASE,
)
LEVEL_UP_RE = re.compile(
    r"(?:Welcome to level (\d+)|You advance to level (\d+)|You raise a level|You have gained a level)",
    re.IGNORECASE,
)
MANA_COST_HELP_RE = re.compile(
    r"(?:cost|uses|mana|bp|blood|psi)[:\s]+(\d+)\s*(?:mana|bp|blood|psi)?",
    re.IGNORECASE,
)
TRAINER_HELP_NPC_RE = re.compile(
    r"(?:guildmaster|trainer|master|instructor)\s+(?:named\s+|is\s+)?([A-Z][A-Za-z'\- ]{2,30})"
    r"|([A-Z][A-Za-z'\-]{2,20})\s+the\s+(?:[A-Za-z]+\s+)?(?:guildmaster|trainer|master)",
    re.IGNORECASE,
)


@dataclass
class TrainerLocation:
    room_key: str
    vnum: int
    title: str
    area: str
    mob_name: Optional[str]
    reason: str
    path: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class CombatRotationPlan:
    class_name: str
    pre_combat_buffs: list[str]
    combat_actions: list[CombatActionSpec]
    heal_actions: list[str]
    excluded_for_bp: list[str] = field(default_factory=list)
    excluded_for_immunity: list[str] = field(default_factory=list)
    excluded_unpractised: list[str] = field(default_factory=list)
    notes: str = ""


class SkillsManager:
    """Autonomous skill training & per-class combat rotation planner."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        survival: SurvivalPlanner,
        blood: Optional[Any] = None,
        *,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.survival = survival
        self.blood = blood
        self.knowledge = knowledge
        self.world_intel = world_intel
        self._wall_clock = wall_clock
        self._train_stats_backoff_until: float = 0.0
        self._skill_training_backoff_until: float = 0.0
        self._last_practiced_skill: Optional[str] = None
        self.integration: Optional[Any] = None

    def reset_transient_state(self) -> None:
        """Reset transient skill/stat backoff timers when switching character sessions."""
        self._train_stats_backoff_until = 0.0
        self._skill_training_backoff_until = 0.0
        self._last_practiced_skill = None

    def get_recommended_training_plan(
        self,
        level: int,
        classes: list[str] | str,
        known_skills: Optional[set[str] | list[str]] = None,
        *,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Return prioritized skill/spell training candidates for single or multiclass characters."""
        if self.world_intel is None:
            return []
        rec = self.world_intel.recommend_for_character(
            level=level, classes=classes, known_skills=known_skills or (), limit=limit
        )
        abilities = list(rec.get("abilities") or [])
        for item in abilities:
            nm = str(item.get("name") or "").strip()
            if not nm:
                continue
            if self.knowledge is not None and hasattr(self.knowledge, "query_unified_guidance"):
                try:
                    ug = self.knowledge.query_unified_guidance(
                        nm,
                        domain="mechanic",
                        class_name=classes if isinstance(classes, str) else (classes[0] if classes else None),
                        level=level,
                        world_intel=self.world_intel,
                    )
                    item["provenance_tier"] = ug.get("provenance_tier")
                    item["uncertainty_flags"] = list(ug.get("uncertainty_flags") or [])
                    item["contradictions_detected"] = bool(ug.get("contradictions_detected"))
                except Exception:
                    pass
            if hasattr(self.world_intel, "get_discovery_guidance"):
                try:
                    dg = self.world_intel.get_discovery_guidance(entity_type="spell", entity_name=nm)
                    ver = [
                        f for f in (dg.get("verified_facts") or [])
                        if f.get("provenance") != "player_supplied"
                    ]
                    item["verified_discovery_facts"] = len(ver)
                    item["untested_help_claims"] = len(dg.get("untested_claims") or [])
                except Exception:
                    pass
        return abilities

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        clk = getattr(self.gate, "_clock", None)
        if clk is not None and clk is not time.monotonic:
            val = float(clk())
            return val if val >= 1_000_000_000.0 else (1_700_000_000.0 + val)
        return float(time.time())

    def is_stat_training_backed_off(self) -> bool:
        if bool(self.db.get_kv("stat_training_disabled", False)):
            return True
        parsed_train = self.parse_help_train()
        if parsed_train.get("disabled"):
            self.db.set_kv("stat_training_disabled", True)
            return True
        clk = getattr(self.gate, "_clock", None)
        now = clk() if clk is not None else time.monotonic()
        return now < self._train_stats_backoff_until

    def is_skill_training_backed_off(self) -> bool:
        clk = getattr(self.gate, "_clock", None)
        now = clk() if clk is not None else time.monotonic()
        return now < self._skill_training_backoff_until

    def note_trainer_cap_line(
        self,
        line: str,
        *,
        char_name: Optional[str] = None,
        class_name: Optional[str] = None,
    ) -> Optional[str]:
        """Record one-time trainer cap if mentioned explicitly (e.g. `everything I can about warmup.`)."""
        clean = strip_ansi(line).strip()
        if not clean or not PRACTICE_TRAINER_CAP_RE.search(clean):
            return None
        skill_hint: Optional[str] = None
        m_about = re.search(r"\babout\s+([A-Za-z][A-Za-z0-9' -]{1,30}?)[.!\"']?$", clean, re.IGNORECASE)
        if m_about:
            skill_hint = m_about.group(1).strip(" .!\"'")
        elif self._last_practiced_skill:
            skill_hint = self._last_practiced_skill
        if not skill_hint:
            return None
        st = self.db.get_character_state()
        cname = char_name or st.get("char_name")
        cls = class_name or st.get("class_name")
        if not cname or not cls:
            return None
        cur_pct = self.db.get_character_skill_pct(cname, cls, skill_hint.lower())
        self.db.mark_skill_trainer_capped(
            char_name=cname,
            class_name=cls,
            skill_name=skill_hint,
            cap_pct=cur_pct if cur_pct is not None else 0,
        )
        return skill_hint

    # ------------------------------------------------------------------
    # 1. Read `help practice` first + classify unlocked skills
    # ------------------------------------------------------------------
    async def ensure_practice_help_read(self) -> Optional[str]:
        return await self._ensure_help_topic_read("practice", cd_prefix="skills:help")

    async def _ensure_help_topic_read(
        self, topic: str, *, cd_prefix: str = "skills:help"
    ) -> Optional[str]:
        body = self.db.get_help_topic_body(topic)
        if body is not None:
            return body
        cd_key = f"{cd_prefix}:{topic.lower()}"
        if self.gate.is_on_cooldown(cd_key):
            return None
        try:
            res = await self.gate.send(f"help {topic}", cooldown_key=cd_key)
        except FailedActionError:
            return None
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
            return body
        return None

    def classify_skill(
        self, skill_name: str, skill_type: str, help_text: Optional[str] = None
    ) -> str:
        low = skill_name.strip().lower()
        if low in SURVIVAL_RECOVERY_SKILLS or "recall" in low or "create " in low:
            return "survival"
        if skill_type.lower() == "weapon" or low in COMBAT_CRITICAL_SKILLS:
            return "combat"
        if skill_type.lower() == "tongue":
            return "utility"

        body = (help_text if help_text is not None else self.db.get_help_topic_body(skill_name)) or ""
        b_low = body.lower()
        if any(w in b_low for w in ("hunger", "thirst", "recall", "restore", "heal", "cure", "hp", "recovery")):
            return "survival"
        if any(w in b_low for w in ("damage", "attack", "combat", "weapon", "armor", "ac ", "hitroll", "damroll")):
            return "combat"
        return "utility"

    def _active_skill_max_penalty_pct(
        self,
        char_name: Optional[str] = None,
        *,
        skill_class: Optional[str] = None,
    ) -> int:
        """Return active dualclass/remort max-skill percentage penalty (e.g. 10 for Class 2)."""
        st = self.db.get_character_state()
        cname = str(char_name or st.get("char_name") or "").strip().lower()
        rstate = None
        if cname:
            rstate = self.db.get_kv(f"remort_state:{cname}")
        if not isinstance(rstate, dict):
            cand = self.db.get_kv("remort_state")
            if isinstance(cand, dict):
                rcname = str(cand.get("char_name") or "").strip().lower()
                if (not cname) or (not rcname) or rcname == cname:
                    rstate = cand
        if not isinstance(rstate, dict):
            return 0
        penalty = max(0, min(50, int(rstate.get("skill_max_penalty_pct") or 0)))
        if penalty <= 0:
            return 0
        stage = str(rstate.get("stage") or "").strip().lower()
        second_cls = str(rstate.get("second_class") or "").strip().lower()
        if stage in ("class2_leveling", "class2_complete"):
            if skill_class and second_cls and str(skill_class).strip().lower() != second_cls:
                # Class 1 skills restored at re-av retain normal caps; only Class 2 carries -10% penalty
                if stage == "class2_complete":
                    return 0
            return penalty
        return 0

    def get_unlocked_skills_for_character(
        self,
        *,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
        char_name: Optional[str] = None,
        include_deferred: bool = True,
        exclude_no_practice: bool = True,
        respect_practice_cap: bool = False,
    ) -> list[dict[str, Any]]:
        st = self.db.get_character_state()
        cls = class_name or st.get("class_name")
        lvl = level if level is not None else st.get("level")
        cname = char_name or st.get("char_name") or "Player"
        if not cls or lvl is None:
            return []

        eff_lvl = int(lvl)
        now_utc = self._now_utc()
        unlocked = self.db.get_unlocked_skills(cls, eff_lvl)
        existing_rows = self.db.get_character_skills(cname, cls)
        existing_map = {
            r["skill_name"].lower(): r
            for r in existing_rows
        }
        seen_names: set[str] = set()
        merged_entries: list[dict[str, Any]] = []
        for sk in unlocked:
            name_low = sk["name"].strip().lower()
            seen_names.add(name_low)
            merged_entries.append(sk)
        # Also include verified character_skills learned from live `practice` before `slist` crawl
        for cs in existing_rows:
            name_low = str(cs.get("skill_name") or "").strip().lower()
            if not name_low or name_low in seen_names:
                continue
            ulvl = int(cs.get("unlocked_level") or 1)
            if ulvl <= eff_lvl:
                seen_names.add(name_low)
                merged_entries.append(
                    {
                        "class": cls,
                        "type": cs.get("skill_type") or "Skill",
                        "level": ulvl,
                        "name": name_low,
                        "adept_pct": int(cs.get("adept_pct") or 95),
                    }
                )

        enriched: list[dict[str, Any]] = []
        for sk in merged_entries:
            name_low = sk["name"].strip().lower()
            cat = self.classify_skill(sk["name"], sk["type"])
            cur_row = existing_map.get(name_low)
            cur_pct = int(cur_row["current_pct"]) if cur_row else 0
            trainer_capped = bool(cur_row.get("trainer_capped")) if cur_row else False
            trainer_cap_pct = cur_row.get("trainer_cap_pct") if cur_row else None
            practice_verified = bool(cur_row.get("practice_verified")) if cur_row else False
            failed_reason = cur_row.get("practice_failed_reason") if cur_row else None
            deferred_until = cur_row.get("deferred_until_utc") if cur_row else None
            min_pos = (cur_row.get("min_pos") if cur_row else None) or sk.get("min_pos")
            required_style = (cur_row.get("required_style") if cur_row else None) or sk.get("required_style")
            is_deferred = bool(deferred_until is not None and float(deferred_until) > now_utc)
            if is_deferred and not include_deferred:
                continue
            base_adept = int(sk["adept_pct"])
            penalty = self._active_skill_max_penalty_pct(cname, skill_class=str(sk.get("class") or cls))
            adept = max(1, base_adept - penalty) if penalty > 0 else base_adept
            usable = cur_pct > 0
            is_no_practice = (name_low in NO_PRACTICE) or (str(sk.get("type") or "").strip().lower() == "tongue")
            at_practice_cap = bool(
                trainer_capped or (trainer_cap_pct is not None and cur_pct >= int(trainer_cap_pct))
            )
            needs_training = (
                (not trainer_capped)
                and (cur_pct < adept)
                and (not is_deferred)
                and (not (exclude_no_practice and is_no_practice))
                and (not (respect_practice_cap and at_practice_cap))
            )
            enriched.append(
                {
                    "class": sk["class"],
                    "type": sk["type"],
                    "level": int(sk["level"]),
                    "name": sk["name"],
                    "adept_pct": adept,
                    "base_adept_pct": base_adept,
                    "skill_max_penalty_pct": penalty,
                    "current_pct": cur_pct,
                    "min_pos": min_pos,
                    "required_style": required_style,
                    "no_practice": is_no_practice,
                    "trainer_capped": trainer_capped,
                    "trainer_cap_pct": trainer_cap_pct,
                    "practice_verified": practice_verified,
                    "practice_failed_reason": failed_reason,
                    "deferred_until_utc": deferred_until,
                    "deferred": is_deferred,
                    "usable": usable,
                    "category": cat,
                    "needs_training": needs_training,
                }
            )
        enriched.sort(
            key=lambda x: (
                PRIORITY_ORDER.get(x["category"], 9),
                x["level"],
                x["name"].lower(),
            )
        )
        return enriched

    def get_practiced_skills_for_character(
        self,
        char_name: Optional[str] = None,
        *,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Return ONLY abilities unlocked by level AND actually practised (> 0%)."""
        return [
            sk
            for sk in self.get_unlocked_skills_for_character(
                class_name=class_name, level=level, char_name=char_name
            )
            if sk["usable"]
        ]

    def ingest_character_slist_entries(
        self,
        entries: list[dict[str, Any]],
        *,
        char_name: Optional[str] = None,
        class_name: Optional[str] = None,
    ) -> int:
        """Persist bare `slist` / `slist <lo> <hi>` character proficiency + MinPos/style without overwriting `skills`."""
        st = self.db.get_character_state()
        cname = str(char_name or st.get("char_name") or "Player").strip() or "Player"
        cls = str(class_name or st.get("class_name") or "Unknown").strip() or "Unknown"
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._now_utc()))
        count = 0
        for ent in entries:
            if not ent.get("has_current"):
                continue
            sk_name = str(ent.get("name") or "").strip().lower()
            if not sk_name:
                continue
            sk_type = str(ent.get("type") or ent.get("entry_type") or "Skill").strip().title()
            cur_pct = int(ent.get("current_pct") or 0)
            max_pct = int(ent.get("adept_pct") or ent.get("max_pct") or 95)
            ulvl = int(ent.get("level") or ent.get("min_level") or 1)
            min_pos = ent.get("min_pos")
            req_style = ent.get("required_style")
            cat = self.classify_skill(sk_name, sk_type)
            self.db.upsert_character_skill(
                char_name=cname,
                class_name=cls,
                skill_type=sk_type,
                skill_name=sk_name,
                unlocked_level=ulvl,
                current_pct=cur_pct,
                adept_pct=max_pct,
                category=cat,
                min_pos=min_pos,
                required_style=req_style,
                overwrite_pct=True,
                practice_verified=True,
                last_verified_at=now_iso,
                clear_deferral=(cur_pct > 0),
            )
            count += 1
        return count

    async def sync_character_slist(
        self,
        *,
        low_level: Optional[int] = None,
        high_level: Optional[int] = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run bare `slist` or `slist <lo> <hi>` to update active character proficiency, MinPos, and style."""
        st = self.db.get_character_state()
        cls_raw = st.get("class_name")
        cname = st.get("char_name") or "Player"
        if not cls_raw:
            return {"synced": False, "skills_updated": 0, "reason": "missing_class"}
        if low_level is not None and high_level is not None:
            cmd = f"slist {int(low_level)} {int(high_level)}"
            cd_key = f"skills:char_slist:{int(low_level)}:{int(high_level)}"
        else:
            cmd = "slist"
            cd_key = "skills:char_slist:all"
        if (not force) and self.gate.is_on_cooldown(cd_key):
            return {"synced": False, "skills_updated": 0, "reason": "cooldown"}
        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key, respect_cooldown=(not force))
        except FailedActionError as exc:
            return {"synced": False, "skills_updated": 0, "reason": str(exc)}
        lines = [strip_ansi(l) for l in (res.lines or [])]
        if not lines:
            return {"synced": False, "skills_updated": 0, "reason": "no_output"}
        entries, _unk = parse_slist_block(str(cls_raw), lines)
        updated = self.ingest_character_slist_entries(entries, char_name=cname, class_name=str(cls_raw))
        if updated > 0:
            self.build_combat_rotation(class_name=str(cls_raw))
        return {"synced": updated > 0, "skills_updated": updated, "entries": len(entries)}

    async def sync_slist_for_character(
        self,
        *,
        class_name: Optional[str] = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Fetch and persist `slist <class>` into `skills` (class table ONLY) and bare `slist` into `character_skills`."""
        st = self.db.get_character_state()
        cls_raw = class_name or st.get("class_name")
        cname = st.get("char_name") or "Player"
        cls_parts = split_class_names(cls_raw)
        if not cls_parts:
            return {"synced": False, "classes": [], "skills_upserted": 0, "reason": "missing_class"}

        total_upserted = 0
        char_updated = 0
        synced_classes: list[str] = []
        for one_cls in cls_parts:
            existing_all = self.db.get_unlocked_skills(one_cls, 100)
            if existing_all and not force:
                continue
            cd_key = f"skills:slist:{one_cls.lower()}"
            if (not force) and self.gate.is_on_cooldown(cd_key):
                continue
            cmd = f"slist {one_cls.lower()}"
            used_bare_fallback = False
            try:
                res = await self.gate.send(cmd, cooldown_key=cd_key, respect_cooldown=(not force))
            except FailedActionError:
                continue
            lines = [strip_ansi(l) for l in (res.lines or [])]
            joined_low = "\n".join(lines).lower()
            if (not lines or "huh?" in joined_low or "no such class" in joined_low or "syntax" in joined_low) and len(cls_parts) == 1:
                used_bare_fallback = True
                try:
                    res = await self.gate.send("slist", cooldown_key=f"{cd_key}:bare", respect_cooldown=False)
                    lines = [strip_ansi(l) for l in (res.lines or [])]
                except FailedActionError:
                    lines = []
            if not lines:
                continue
            entries, _unknown = parse_slist_block(one_cls, lines)
            if entries:
                has_char_entries = any(bool(e.get("has_current")) for e in entries)
                if has_char_entries:
                    char_updated += self.ingest_character_slist_entries(
                        entries,
                        char_name=cname,
                        class_name=str(cls_raw or one_cls),
                    )
                if (not has_char_entries) or used_bare_fallback:
                    for ent in entries:
                        self.db.upsert_skill(
                            class_name=one_cls,
                            entry_type=str(ent.get("type") or "Skill"),
                            level=int(ent.get("level") or 1),
                            name=str(ent["name"]),
                            adept_pct=int(ent.get("adept_pct") or 95),
                            min_pos=ent.get("min_pos"),
                            required_style=ent.get("required_style"),
                        )
                        total_upserted += 1
                synced_classes.append(one_cls)
        if total_upserted > 0 or char_updated > 0:
            self.build_combat_rotation(class_name=cls_raw)
        return {
            "synced": bool(synced_classes),
            "classes": synced_classes,
            "skills_upserted": total_upserted,
            "character_skills_updated": char_updated,
        }

    def _equipped_weapon_skill_candidates(self) -> set[str]:
        """Resolve candidate weapon skill names for the currently wielded weapon."""
        candidates: set[str] = set()
        raw_wt = str(self.db.get_kv("equipped_weapon_type") or "").strip().lower()
        if not raw_wt:
            for g in self.db.get_equipped_gear():
                slot_low = str(g.get("slot") or "").lower()
                if slot_low in ("wield", "wielded", "main_hand", "weapon") and g.get("item_name"):
                    item_row = self.db.conn.execute(
                        "SELECT raw_identify_text FROM items WHERE LOWER(name) = LOWER(?) LIMIT 1",
                        (g["item_name"],),
                    ).fetchone()
                    txt = str((item_row["raw_identify_text"] if item_row else "") or g["item_name"]).lower()
                    for wt in ("sword", "dagger", "pierce", "slash", "bludgeon", "mace", "axe", "whip", "polearm", "staff", "spear", "flail", "claw", "pugilism", "talon"):
                        if wt in txt:
                            raw_wt = wt
                            break
                    if raw_wt:
                        break
        if not raw_wt:
            return candidates
        candidates.add(raw_wt)
        candidates.add(f"{raw_wt}s")
        candidates.add(f"{raw_wt} arms")
        alias_map: dict[str, tuple[str, ...]] = {
            "slash": ("swords", "long blades", "slash", "bludgeon"),
            "sword": ("swords", "long blades", "slash"),
            "pierce": ("daggers", "pierce", "short blades"),
            "dagger": ("daggers", "pierce", "short blades"),
            "bludgeon": ("maces", "bludgeon", "hammers"),
            "mace": ("maces", "bludgeon"),
            "claw": ("talonous arms", "claw"),
            "talon": ("talonous arms", "claw"),
            "whip": ("whips", "whip"),
            "pugilism": ("pugilism",),
        }
        for k, vals in alias_map.items():
            if k in raw_wt:
                candidates.update(vals)
        return candidates

    @staticmethod
    def choose_melee_tactical_skill(
        level: int,
        unlocked_names: Optional[set[str]] = None,
    ) -> str:
        """Compare kick (avg (L+1)/2) vs pummel (L30+, min(L, 40) cap -> avg (min(L,40)+1)/2)."""
        lvl = max(1, int(level))
        unlocked_low = {s.strip().lower() for s in (unlocked_names or set())}
        has_kick = (not unlocked_low) or ("kick" in unlocked_low)
        has_pummel = (not unlocked_low) or ("pummel" in unlocked_low)
        if lvl < 30 or not has_pummel:
            return "kick" if has_kick else "pummel"
        if not has_kick:
            return "pummel"
        kick_avg = (lvl + 1) / 2.0
        pummel_cap = min(lvl, 40)
        pummel_avg = (pummel_cap + 1) / 2.0
        # Kick overtakes capped pummel above L40; inside L30..40 pummel matches kick peak cleanly.
        return "pummel" if pummel_avg >= kick_avg else "kick"

    @staticmethod
    def get_tactical_practice_weight(
        skill_name: str,
        level: int,
        unlocked_names: Optional[set[str]] = None,
    ) -> float:
        """Give pummel a ~33% training/priority share when weaker than kick (> L40)."""
        low = skill_name.strip().lower()
        lvl = max(1, int(level))
        unlocked_low = {s.strip().lower() for s in (unlocked_names or set())}
        if low == "pummel" and lvl > 40 and ((not unlocked_low) or ("kick" in unlocked_low)):
            return 0.33
        return 1.0

    def get_untrained_unlocked_skills(
        self,
        *,
        class_name: Optional[str] = None,
        level: Optional[int] = None,
        char_name: Optional[str] = None,
        respect_practice_cap: bool = False,
    ) -> list[dict[str, Any]]:
        untrained = [
            sk
            for sk in self.get_unlocked_skills_for_character(
                class_name=class_name,
                level=level,
                char_name=char_name,
                include_deferred=False,
                exclude_no_practice=True,
                respect_practice_cap=respect_practice_cap,
            )
            if sk["needs_training"]
        ]
        weapon_cands = self._equipped_weapon_skill_candidates()
        eff_lvl = int(level if level is not None else (self.db.get_character_state().get("level") or 1))
        unlocked_names = {s["name"].strip().lower() for s in untrained}
        untrained.sort(
            key=lambda x: (
                0 if x["name"].strip().lower() in weapon_cands else 1,
                PRIORITY_ORDER.get(x["category"], 9),
                -self.get_tactical_practice_weight(x["name"], eff_lvl, unlocked_names),
                x["level"],
                x["name"].lower(),
            )
        )
        return untrained

    async def use_frenzy_warcry(
        self,
        *,
        command: Optional[str] = None,
    ) -> dict[str, Any]:
        """Trigger warcry/frenzy (1200s/120s) or warmup (4h/60s cramps/600s) with persisted cooldowns."""
        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        cname = st.get("char_name")
        now_u = self._now_utc()

        chosen_cmd = command
        if chosen_cmd is None:
            usable_cands: list[str] = []
            for cand in ("warcry", "frenzy", "warmup"):
                if self.db.character_has_usable_skill(cls, cand, lvl, char_name=cname):
                    usable_cands.append(cand)
            if not usable_cands:
                return {"activated": False, "reason": "no_frenzy_warcry_skill"}
            chosen_cmd = usable_cands[0]
            for cand in usable_cands:
                cd_val = self.db.get_kv(f"skills:{cand}_cooldown_until_utc")
                is_cd = False
                if cd_val is not None:
                    try:
                        is_cd = now_u < float(cd_val)
                    except (TypeError, ValueError):
                        is_cd = False
                if not is_cd:
                    chosen_cmd = cand
                    break

        if not chosen_cmd:
            return {"activated": False, "reason": "no_frenzy_warcry_skill"}

        cd_until = self.db.get_kv(f"skills:{chosen_cmd}_cooldown_until_utc")
        if cd_until is not None:
            try:
                if now_u < float(cd_until):
                    return {"activated": False, "command": chosen_cmd, "reason": "cooldown_active"}
            except (TypeError, ValueError):
                pass

        warm_active = bool(self.db.get_kv("skills:warmup_active"))
        warm_off = bool(self.db.get_kv("skills:warmup_off"))
        if chosen_cmd == "warmup" and not warm_off:
            w_max = self.db.get_kv("skills:warmup_max_hp")
            cur_hp_max = int(st.get("hp_max") or 0)
            if (
                isinstance(w_max, dict)
                and w_max.get("level") == lvl
                and int(w_max.get("hp_max") or 0) > 0
                and cur_hp_max >= int(w_max.get("hp_max") or 0)
            ):
                self.db.set_kv("skills:warmup_cooldown_until_utc", now_u + 600.0)
                return {
                    "activated": False,
                    "command": "warmup",
                    "cooldown_sec": 600.0,
                    "already_active": True,
                    "reason": "warmup_active_across_restart",
                }

        try:
            res = await self.gate.send(
                chosen_cmd,
                cooldown_key=f"skills:{chosen_cmd}",
                respect_cooldown=False,
            )
        except FailedActionError as exc:
            cramps_exc = "cramps" in str(exc).lower()
            if cramps_exc:
                fail_cd = 3600.0 if (warm_active and not warm_off) else 60.0
            else:
                fail_cd = 600.0 if chosen_cmd == "warmup" else 120.0
            self.db.set_kv(f"skills:{chosen_cmd}_cooldown_until_utc", now_u + fail_cd)
            return {"activated": False, "command": chosen_cmd, "cooldown_sec": fail_cd, "reason": str(exc)}

        joined = "\n".join(strip_ansi(l) for l in (res.lines or [])).lower()
        if chosen_cmd == "warmup":
            cramps_hit = "cramps" in joined
            warmup_ok = "rigorous warm-up" in joined and not cramps_hit
            fail_hit = cramps_hit or any(
                tok in joined
                for tok in ("too tired", "recovering", "failed", "not ready", "huh?", "can't", "cannot")
            )
            if warmup_ok or (res.outcome == "ok" and not fail_hit and joined.strip()):
                self.db.set_kv("skills:warmup_active", True)
                self.db.set_kv("skills:warmup_off", False)
                hp_cap = int(st.get("hp_max") or 0)
                if hp_cap > 0:
                    self.db.set_kv("skills:warmup_max_hp", {"level": lvl, "hp_max": hp_cap})
                self.db.set_kv("skills:warmup_cooldown_until_utc", now_u + 14400.0)
                return {"activated": True, "command": "warmup", "cooldown_sec": 14400.0, "lines": res.lines}
            if cramps_hit:
                already_on = bool(warm_active and not warm_off)
                fail_cd = 3600.0 if already_on else 60.0
                self.db.set_kv("skills:warmup_cooldown_until_utc", now_u + fail_cd)
                return {
                    "activated": False,
                    "command": "warmup",
                    "cooldown_sec": fail_cd,
                    "already_active": already_on,
                    "reason": "warmup_already_active_cramps" if already_on else (joined[:120] or "cramps_failed"),
                }
            self.db.set_kv("skills:warmup_cooldown_until_utc", now_u + 600.0)
            return {
                "activated": False,
                "command": "warmup",
                "cooldown_sec": 600.0,
                "reason": joined[:120] or "failed",
            }

        success_hit = (
            "adrenaline is charged" in joined
            or "bloodlust" in joined
            or "filled with rage" in joined
            or "let out a mighty" in joined
        )
        fail_hit = any(
            tok in joined
            for tok in ("too tired", "recovering", "failed", "not ready", "huh?", "can't", "cannot")
        )
        if success_hit or (res.outcome == "ok" and not fail_hit and joined.strip()):
            self.db.set_kv(f"skills:{chosen_cmd}_cooldown_until_utc", now_u + 1200.0)
            return {"activated": True, "command": chosen_cmd, "cooldown_sec": 1200.0, "lines": res.lines}

        self.db.set_kv(f"skills:{chosen_cmd}_cooldown_until_utc", now_u + 120.0)
        return {"activated": False, "command": chosen_cmd, "cooldown_sec": 120.0, "reason": joined[:120] or "failed"}

    # ------------------------------------------------------------------
    # 2. Discover class trainer from map + help text (never hardcoded)
    # ------------------------------------------------------------------
    def _extract_help_trainer_hints(self, class_name: str) -> tuple[list[str], list[str]]:
        cls_parts = split_class_names(class_name) or [class_name]
        npc_hints: list[str] = []
        place_hints: list[str] = [*(c.lower() for c in cls_parts), "guild", "trainer", "guildmaster"]
        topics = [*cls_parts, "practice", "guild", "train"]
        for topic in topics:
            body = self.db.get_help_topic_body(topic)
            if not body:
                continue
            for m in TRAINER_HELP_NPC_RE.finditer(body):
                cand = (m.group(1) or m.group(2) or "").strip()
                if cand and len(cand) >= 3 and cand.lower() not in npc_hints:
                    npc_hints.append(cand.lower())
            for m_place in re.finditer(
                r"(?:in|at|visit)\s+(?:the\s+)?([A-Z][A-Za-z' -]{3,35}(?:Guild|Hall|Temple|Sanctuary|Academy|School|Tower|Vault))",
                body,
            ):
                ph = m_place.group(1).strip().lower()
                if ph not in place_hints:
                    place_hints.append(ph)
        return npc_hints, place_hints

    async def find_class_trainer(
        self,
        *,
        class_name: Optional[str] = None,
        from_room_key: Optional[str] = None,
    ) -> Optional[TrainerLocation]:
        st = self.db.get_character_state()
        cls = class_name or st.get("class_name")
        start_key = from_room_key or st.get("room_key")
        if not cls:
            return None

        cls_parts = split_class_names(cls) or [cls]
        cls_lows = [c.lower() for c in cls_parts]

        # Read help practice & help <class> before searching
        await self.ensure_practice_help_read()
        for one_cls in cls_parts:
            await self._ensure_help_topic_read(one_cls, cd_prefix="skills:help_class")

        npc_hints, place_hints = self._extract_help_trainer_hints(cls)

        rooms = self.db.conn.execute("SELECT * FROM rooms").fetchall()
        spawn_rows = self.db.conn.execute(
            "SELECT mob_name, room_key FROM mob_spawns"
        ).fetchall()
        spawns_by_room: dict[str, list[str]] = {}
        for sr in spawn_rows:
            spawns_by_room.setdefault(sr["room_key"], []).append(sr["mob_name"])

        best_score = 0
        best_loc: Optional[TrainerLocation] = None

        for r in rooms:
            r_key = r["room_key"]
            title = r["title"] or ""
            area = r["area"] or ""
            desc = r["description"] or ""
            title_low = title.lower()
            desc_low = desc.lower()

            try:
                mobs_seen = json.loads(r["mobs_seen_json"] or "[]")
            except json.JSONDecodeError:
                mobs_seen = []
            all_mobs = list(dict.fromkeys([*mobs_seen, *spawns_by_room.get(r_key, [])]))

            score = 0
            matched_mob: Optional[str] = None
            reasons: list[str] = []

            for mob in all_mobs:
                m_low = mob.lower()
                if any(h in m_low for h in npc_hints):
                    score += 50
                    matched_mob = mob
                    reasons.append(f"help_npc_match:{mob}")
                if any(cl in m_low for cl in cls_lows) and any(k in m_low for k in ("guildmaster", "trainer", "master", "mentor")):
                    score += 45
                    matched_mob = mob
                    reasons.append(f"class_trainer_mob:{mob}")
                elif any(k in m_low for k in ("skills master", "skill master", "practice master")):
                    score += 25
                    matched_mob = matched_mob or mob
                    reasons.append(f"skills_master_mob:{mob}")
                elif any(k in m_low for k in ("guildmaster", "trainer")):
                    score += 20
                    matched_mob = matched_mob or mob
                    reasons.append(f"trainer_mob:{mob}")

            if any(cl in title_low for cl in cls_lows) and any(
                k in title_low for k in ("guild", "trainer", "training", "academy", "school", "hall", "sanctuary")
            ):
                score += 40
                reasons.append("class_guild_title")
            elif any(h not in cls_lows and h not in ("guild", "trainer", "guildmaster") and h in title_low for h in place_hints):
                score += 35
                reasons.append("help_place_title")
            elif any(cl in desc_low for cl in cls_lows) and any(
                k in desc_low for k in ("guildmaster", "trainer", "practice", "train")
            ):
                score += 25
                reasons.append("class_trainer_desc")
            elif any(k in title_low for k in ("training room", "training hall", "practice room")):
                score += 15
                reasons.append("training_room_title")

            if score <= 0:
                continue

            path: list[tuple[str, str]] = []
            if start_key and start_key != r_key:
                st_tr = self.db.get_character_state()
                char_lvl = int(st_tr["level"]) if st_tr.get("level") is not None else None
                found_path = find_shortest_path(
                    self.db,
                    start_key,
                    r_key,
                    avoid_dangerous=True,
                    char_level=char_lvl,
                    now_utc=self._now_utc(),
                )
                if found_path is None:
                    continue
                path = found_path

            # Slight preference for closer trainers if tied
            adj_score = score - (len(path) * 0.1)
            if best_loc is None or adj_score > best_score:
                best_score = adj_score
                best_loc = TrainerLocation(
                    room_key=r_key,
                    vnum=int(r["vnum"]),
                    title=title,
                    area=area,
                    mob_name=matched_mob,
                    reason=", ".join(reasons),
                    path=path,
                )

        # Optional Cartobot fallback trainer hint if local rooms/spawns yielded nothing
        if best_loc is None:
            try:
                cb_rooms = self.db.list_cartobot_rooms()
                cb_mobs = self.db.list_cartobot_mobs()
                trainer_areas = {
                    str(ga).strip().lower()
                    for mb in cb_mobs
                    if any(k in str(mb.get("mob_line") or "").lower() for k in ("trainer", "guildmaster", "master", *cls_lows))
                    for ga in (mb.get("guessed_areas") or [])
                }
                for cr in cb_rooms:
                    v_int = int(cr["vnum"])
                    c_title = str(cr.get("name") or "")
                    c_area = str(cr.get("area") or "")
                    ct_low = c_title.lower()
                    if not (
                        v_int == 1729
                        or any(k in ct_low for k in ("training room", "training hall", "practice room", "guildmaster", "academy"))
                        or (any(cl in ct_low for cl in cls_lows) and any(k in ct_low for k in ("guild", "trainer", "hall")))
                    ):
                        continue
                    rk_cb = f"{v_int}::{c_title}::{c_area}"
                    loc_rows = self.db.get_rooms_by_vnum(v_int)
                    target_rk = loc_rows[0]["room_key"] if loc_rows else rk_cb
                    path_cb: list[tuple[str, str]] = []
                    if start_key and start_key != target_rk:
                        st_tr = self.db.get_character_state()
                        char_lvl = int(st_tr["level"]) if st_tr.get("level") is not None else None
                        found_cb = find_shortest_path(
                            self.db,
                            start_key,
                            target_rk,
                            avoid_dangerous=True,
                            char_level=char_lvl,
                            now_utc=self._now_utc(),
                            allow_cartobot=True,
                        )
                        if found_cb is None:
                            continue
                        path_cb = found_cb
                    best_loc = TrainerLocation(
                        room_key=target_rk,
                        vnum=v_int,
                        title=c_title,
                        area=c_area,
                        mob_name=next((mb.get("mob_line") for mb in cb_mobs if c_area.lower() in [a.lower() for a in (mb.get("guessed_areas") or [])]), None),
                        reason="cartobot_trainer_hint" + (":known_mob" if c_area.lower() in trainer_areas else ""),
                        path=path_cb,
                    )
                    break
            except Exception:
                pass

        return best_loc

    async def travel_to_trainer(
        self,
        trainer: TrainerLocation,
        *,
        mapper: Optional[Any] = None,
    ) -> bool:
        st = self.db.get_character_state()
        cur_key = st.get("room_key")
        if cur_key == trainer.room_key:
            return True

        path = trainer.path
        if cur_key and (not path or path[-1][1] != trainer.room_key):
            char_lvl = int(st["level"]) if st.get("level") is not None else None
            path = (
                find_shortest_path(
                    self.db,
                    cur_key,
                    trainer.room_key,
                    avoid_dangerous=True,
                    char_level=char_lvl,
                    now_utc=self._now_utc(),
                )
                or []
            )

        if not path and cur_key != trainer.room_key:
            return False

        for idx, (direction, dest_key) in enumerate(path):
            if mapper is not None:
                ok, _ = await mapper.step_move(direction, expected_to_key=dest_key)
                if not ok:
                    return False
            else:
                try:
                    res = await self.gate.send(
                        direction, cooldown_key=f"skills:move:{direction}:{idx}"
                    )
                except FailedActionError:
                    return False
                if res.outcome != "ok":
                    return False
                dest_room = self.db.get_room(dest_key)
                if dest_room:
                    self.db.update_character_vitals(
                        room_key=dest_key,
                        room_vnum=dest_room["vnum"],
                        room_title=dest_room["title"],
                        room_area=dest_room["area"],
                    )
        return True

    # ------------------------------------------------------------------
    # 3. Parse `practice`, spend points in priority order, track pct
    # ------------------------------------------------------------------
    def parse_practice_output(
        self,
        lines: list[str],
        *,
        class_name: Optional[str] = None,
        char_name: Optional[str] = None,
        authoritative: bool = False,
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        cls = class_name or st.get("class_name") or "Unknown"
        cname = char_name or st.get("char_name") or "Player"
        lvl = int(st.get("level") or 0)

        cls_parts = split_class_names(cls)
        cls_keys = list(dict.fromkeys([cls.strip().lower(), *(c.lower() for c in cls_parts)]))
        placeholders = ",".join("LOWER(?)" for _ in cls_keys)
        slist_rows = {
            r["name"].strip().lower(): r
            for r in self.db.conn.execute(
                f"SELECT * FROM skills WHERE LOWER(class) IN ({placeholders})", tuple(cls_keys)
            ).fetchall()
        }

        practices_left: Optional[int] = None
        parsed_skills: dict[str, int] = {}
        unknown: list[str] = []
        current_section: Optional[str] = None
        section_map = {
            "spells": "Spell",
            "skills": "Skill",
            "weapons": "Weapon",
            "traps": "Trap",
            "tongues": "Tongue",
        }
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._now_utc()))

        for raw in lines:
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            low = clean.lower()

            m_sec = re.match(r"^\[([A-Za-z ]+)\]$", clean)
            if m_sec:
                sec_key = m_sec.group(1).strip().lower()
                if sec_key in section_map:
                    current_section = section_map[sec_key]
                continue

            m_left = PRACTICE_LEFT_RE.search(clean)
            if m_left and any(w in low for w in ("practice", "session")):
                practices_left = int(m_left.group(1))
                continue

            if PRACTICE_NO_SESSIONS_RE.search(clean):
                practices_left = 0
                continue

            if PRACTICE_GAIN_RE.match(clean):
                continue

            has_pct_pair = bool(PRACTICE_PAIR_RE.search(clean))
            if (not has_pct_pair) and (
                low.startswith("---")
                or low.startswith("===")
                or low.startswith("skill")
                or low.startswith("spell")
                or low.startswith("weapon")
                or low.startswith("tongue")
                or low.startswith("you have not learned")
            ):
                continue

            matches = list(PRACTICE_PAIR_RE.finditer(clean))
            if matches:
                consumed_ok = True
                for m in matches:
                    sk_raw = m.group(1).strip().lower()
                    pct = int(m.group(2))
                    sk_clean = re.sub(r"^(?:spell|skill|weapon|tongue)\s*:\s*", "", sk_raw).strip()
                    if not sk_clean or pct > 100:
                        consumed_ok = False
                        continue
                    parsed_skills[sk_clean] = pct
                    smeta = slist_rows.get(sk_clean)
                    if current_section in ("Weapon", "Tongue", "Trap"):
                        sk_type = current_section
                    elif smeta:
                        sk_type = smeta["type"]
                    else:
                        sk_type = current_section or "Skill"
                    adept = int(smeta["adept_pct"]) if smeta else 95
                    ulvl = int(smeta["level"]) if smeta else lvl
                    cat = self.classify_skill(sk_clean, sk_type)
                    self.db.upsert_character_skill(
                        char_name=cname,
                        class_name=cls,
                        skill_type=sk_type,
                        skill_name=sk_clean,
                        unlocked_level=ulvl,
                        current_pct=pct,
                        adept_pct=adept,
                        category=cat,
                        overwrite_pct=authoritative,
                        practice_verified=True,
                        last_verified_at=now_iso,
                        clear_deferral=(pct > 0),
                    )
                if consumed_ok:
                    continue

            unknown.append(clean)
            self.db.log_unknown_line(
                raw_ansi=raw,
                plain_text=clean,
                context_mode="skills_practice",
                room_vnum=st.get("room_vnum"),
                in_combat=bool(st.get("in_combat")),
            )

        if practices_left is not None:
            self.db.update_character_vitals(practice_points=practices_left)

        if authoritative and (parsed_skills or practices_left is not None):
            self.db.set_kv(
                f"practice_sync_meta:{cname.strip().lower()}:{cls.strip().lower()}",
                {
                    "verified": True,
                    "char_name": cname,
                    "class_name": cls,
                    "level": lvl,
                    "practice_points": practices_left,
                    "skill_count": len(parsed_skills),
                    "synced_at_utc": self._now_utc(),
                },
            )

        return {
            "practice_points": practices_left,
            "skills": parsed_skills,
            "unknown_count": len(unknown),
        }

    async def sync_practice_status(
        self,
        *,
        force: bool = False,
        cooldown_key: str = "skills:sync_practice",
    ) -> dict[str, Any]:
        """Query `practice` to verify persisted percentages & session count (e.g. startup/reconnect)."""
        st = self.db.get_character_state()
        cls = st.get("class_name")
        cname = st.get("char_name") or "Player"
        if not cls:
            return {"synced": False, "restricted_to_trainer": False, "reason": "missing_class"}

        if (not force) and self.gate.is_on_cooldown(cooldown_key):
            return {"synced": False, "restricted_to_trainer": False, "reason": "cooldown"}

        try:
            res = await self.gate.send(
                "practice",
                cooldown_key=cooldown_key,
                respect_cooldown=(not force),
            )
        except FailedActionError as exc:
            return {"synced": False, "restricted_to_trainer": False, "reason": str(exc)}

        if not res.lines:
            return {
                "synced": False,
                "restricted_to_trainer": False,
                "reason": res.failure_reason or "no_output",
            }

        joined = "\n".join(strip_ansi(l) for l in res.lines)
        if PRACTICE_NO_TRAINER_RE.search(joined):
            self.db.set_kv("practice_query_requires_trainer", True)
            return {
                "synced": False,
                "restricted_to_trainer": True,
                "reason": "trainer_required",
            }

        parsed = self.parse_practice_output(
            res.lines,
            class_name=cls,
            char_name=cname,
            authoritative=True,
        )
        if parsed["skills"] or parsed["practice_points"] is not None:
            self.db.set_kv("practice_query_requires_trainer", False)
            self.build_combat_rotation(class_name=cls)
            hub = getattr(self, "integration", None)
            if hub is not None and hasattr(hub, "emit"):
                try:
                    hub.emit(
                        "practice_synced",
                        {
                            "practice_points": parsed.get("practice_points"),
                            "skill_count": len(parsed.get("skills") or []),
                        },
                        source="skills.sync_practice_status",
                    )
                except Exception:
                    pass
            return {"synced": True, "restricted_to_trainer": False, **parsed}

        return {
            "synced": False,
            "restricted_to_trainer": False,
            "reason": res.failure_reason or "unparsed_practice_output",
        }

    async def ensure_train_help_read(self) -> Optional[str]:
        return await self._ensure_help_topic_read("train", cd_prefix="skills:help_train")

    def parse_help_train(self, help_text: Optional[str] = None) -> dict[str, Any]:
        """Extract verified trainable stats strictly from `help train` (never guess)."""
        body = help_text if help_text is not None else self.db.get_help_topic_body("train")
        if not body:
            cap = self.db.get_command_capture("help train")
            if cap:
                body = cap.get("plain_text")
        if not body or not body.strip() or "no help on that word" in body.lower():
            return {"verified": False, "disabled": False, "stats": []}

        plain = strip_ansi(body)
        if re.search(
            r"\b(?:no\s+longer\s+functional|not\s+functional|must\s+keep\s+your\s+assigned\s+attributes)\b",
            plain,
            re.IGNORECASE,
        ):
            return {"verified": False, "disabled": True, "stats": []}

        found: list[str] = []

        def _add_tok(tok: str) -> None:
            key = tok.strip(" .,'\"<>[]()|/:;").lower()
            canon = TRAIN_STAT_ALIASES.get(key)
            if canon and canon not in found:
                found.append(canon)

        for m_syn in re.finditer(r"Syntax:\s*train\s+([^\n]+)", plain, re.IGNORECASE):
            for tok in re.split(r"[|<>\[\]()/,\s]+", m_syn.group(1)):
                if tok:
                    _add_tok(tok)

        for alias in TRAIN_STAT_ALIASES:
            if re.search(rf"\b{re.escape(alias)}\b", plain, re.IGNORECASE):
                _add_tok(alias)

        return {"verified": bool(found), "disabled": False, "stats": found}

    async def train_stats_at_trainer(
        self,
        *,
        mapper: Optional[Any] = None,
        max_trains: int = 20,
    ) -> dict[str, Any]:
        """Read `help train`, go to verified class trainer, and spend train_points by class priority."""
        st = self.db.get_character_state()
        cls = st.get("class_name")
        train_pts = int(st.get("train_points") or 0)
        if not cls:
            return {"trained": [], "train_points": train_pts, "reason": "missing_character_state"}
        if train_pts <= 0:
            return {"trained": [], "train_points": 0, "reason": "no_train_points"}

        await self.ensure_train_help_read()
        parsed_help = self.parse_help_train()
        verified_stats: list[str] = list(parsed_help.get("stats") or [])
        clk = getattr(self.gate, "_clock", None)
        now_t = clk() if clk is not None else time.monotonic()
        if parsed_help.get("disabled"):
            self.db.set_kv("stat_training_disabled", True)
            self._train_stats_backoff_until = now_t + 31_536_000.0
            return {
                "trained": [],
                "train_points": train_pts,
                "disabled": True,
                "reason": "help_train_disabled",
            }
        if not parsed_help.get("verified") or not verified_stats:
            self._train_stats_backoff_until = now_t + 120.0
            return {"trained": [], "train_points": train_pts, "reason": "help_train_unverified"}

        trainer = await self.find_class_trainer(class_name=cls, from_room_key=st.get("room_key"))
        if trainer is None:
            self._train_stats_backoff_until = now_t + 120.0
            return {"trained": [], "train_points": train_pts, "reason": "trainer_not_found"}

        if st.get("room_key") != trainer.room_key:
            moved = await self.travel_to_trainer(trainer, mapper=mapper)
            if not moved:
                self._train_stats_backoff_until = now_t + 120.0
                return {"trained": [], "train_points": train_pts, "reason": "travel_failed"}

        # Optional `train` inspection to read live sessions / available options
        try:
            tres0 = await self.gate.send("train", cooldown_key="skills:train_list")
            if tres0.outcome == "ok" and tres0.lines:
                joined0 = "\n".join(strip_ansi(l) for l in tres0.lines)
                if TRAIN_NO_SESSIONS_RE.search(joined0):
                    self.db.update_character_vitals(train_points=0)
                    return {"trained": [], "train_points": 0, "reason": "no_train_points"}
                m_left = TRAIN_LEFT_RE.search(joined0)
                if m_left and any(w in joined0.lower() for w in ("train", "session")):
                    train_pts = int(m_left.group(1))
                    self.db.update_character_vitals(train_points=train_pts)
                    if train_pts <= 0:
                        return {"trained": [], "train_points": 0, "reason": "no_train_points"}
        except FailedActionError:
            pass

        cls_parts = split_class_names(cls) or [cls]
        merged_pref: list[str] = []
        # Interleave priority positions across all classes in a multi-class combo
        max_len = max(
            len(CLASS_TRAIN_PRIORITY.get(c.strip().lower(), ("str", "con", "dex", "hp")))
            for c in cls_parts
        )
        for pos in range(max_len):
            for c in cls_parts:
                seq = CLASS_TRAIN_PRIORITY.get(c.strip().lower(), ("str", "con", "dex", "hp"))
                if pos < len(seq) and seq[pos] not in merged_pref:
                    merged_pref.append(seq[pos])
        ordered_stats = [s for s in merged_pref if s in verified_stats]
        for s in verified_stats:
            if s not in ordered_stats:
                ordered_stats.append(s)

        if not ordered_stats:
            return {"trained": [], "train_points": train_pts, "reason": "no_verified_priority_stats"}

        trained_summary: list[dict[str, Any]] = []
        maxed_stats: set[str] = set()
        spent = 0

        for stat_kw in ordered_stats:
            while train_pts > 0 and spent < max_trains and stat_kw not in maxed_stats:
                cd_key = f"skills:train:{stat_kw}"
                if self.gate.is_on_cooldown(cd_key):
                    break
                try:
                    res = await self.gate.send(f"train {stat_kw}", cooldown_key=cd_key)
                except FailedActionError:
                    break
                if res.outcome != "ok":
                    maxed_stats.add(stat_kw)
                    break

                joined = "\n".join(strip_ansi(l) for l in res.lines)
                if TRAIN_NO_SESSIONS_RE.search(joined):
                    train_pts = 0
                    self.db.update_character_vitals(train_points=0)
                    break
                if TRAIN_MAXED_RE.search(joined):
                    maxed_stats.add(stat_kw)
                    break

                m_left = TRAIN_LEFT_RE.search(joined)
                m_gain = TRAIN_GAIN_RE.search(joined)
                if m_gain or "increases" in joined.lower() or "you train" in joined.lower():
                    spent += 1
                    if m_left and any(w in joined.lower() for w in ("train", "session")):
                        train_pts = int(m_left.group(1))
                    else:
                        train_pts = max(0, train_pts - 1)
                    updates: dict[str, Any] = {"train_points": train_pts}
                    col = TRAIN_STAT_STATE_COL.get(stat_kw)
                    if col:
                        st_now = self.db.get_character_state()
                        cur_v = st_now.get(col)
                        if cur_v is not None and col not in ("hp_max", "resource_max"):
                            updates[col] = int(cur_v) + 1
                    self.db.update_character_vitals(**updates)
                    trained_summary.append({"stat": stat_kw, "train_points_left": train_pts})
                else:
                    for raw in res.lines:
                        clean = strip_ansi(raw).strip()
                        if clean:
                            self.db.log_unknown_line(
                                raw_ansi=raw,
                                plain_text=clean,
                                context_mode="skills_train",
                                room_vnum=st.get("room_vnum"),
                                in_combat=bool(st.get("in_combat")),
                            )
                    break
            if train_pts <= 0 or spent >= max_trains:
                break

        if not trained_summary and int(self.db.get_character_state().get("train_points") or 0) > 0:
            self._train_stats_backoff_until = now_t + 120.0
        else:
            self._train_stats_backoff_until = 0.0

        return {
            "trained": trained_summary,
            "trainer_room": trainer.room_key,
            "train_points": self.db.get_character_state().get("train_points"),
            "maxed": sorted(maxed_stats),
            "reason": "ok",
        }

    def _defer_skills(
        self,
        skills_list: list[dict[str, Any]],
        *,
        char_name: str,
        class_name: str,
        reason: str,
        backoff_sec: float = 120.0,
    ) -> None:
        defer_until = self._now_utc() + float(backoff_sec)
        for sk in skills_list:
            self.db.record_skill_practice_outcome(
                char_name=char_name,
                class_name=class_name,
                skill_name=sk["name"],
                failed_reason=reason,
                deferred_until_utc=defer_until,
                skill_type=sk["type"],
                unlocked_level=int(sk["level"]),
                adept_pct=int(sk["adept_pct"]),
                category=sk["category"],
            )

    async def train_unlocked_skills(
        self,
        *,
        mapper: Optional[Any] = None,
        max_sessions_per_run: int = 40,
    ) -> dict[str, Any]:
        """Read `help practice`, travel to trainer on verified path, practice & verify pct from game output."""
        await self.ensure_practice_help_read()

        st = self.db.get_character_state()
        cls = st.get("class_name")
        cname = st.get("char_name") or "Player"
        lvl = st.get("level")
        train_pts = int(st.get("train_points") or 0)
        if not cls or lvl is None:
            return {"trained": [], "practice_points": st.get("practice_points"), "reason": "missing_character_state"}

        pts_init = st.get("practice_points")
        if pts_init is not None and int(pts_init) <= 0:
            if train_pts > 0 and not self.is_stat_training_backed_off():
                stat_res = await self.train_stats_at_trainer(mapper=mapper)
                return {
                    "trained": [],
                    "stats_trained": stat_res.get("trained", []),
                    "train_result": stat_res,
                    "practice_points": 0,
                    "train_points": stat_res.get("train_points"),
                    "reason": "no_practice_points",
                }
            return {
                "trained": [],
                "practice_points": 0,
                "reason": "no_practice_points",
            }

        to_train = self.get_untrained_unlocked_skills(class_name=cls, level=int(lvl), char_name=cname)
        trip_candidates = self.get_untrained_unlocked_skills(
            class_name=cls,
            level=int(lvl),
            char_name=cname,
            respect_practice_cap=True,
        )
        if to_train and not trip_candidates:
            # All remaining skills have hit observed trainer caps; avoid wasted trainer trip
            if train_pts > 0 and not self.is_stat_training_backed_off():
                stat_res = await self.train_stats_at_trainer(mapper=mapper)
                return {
                    "trained": [],
                    "stats_trained": stat_res.get("trained", []),
                    "train_result": stat_res,
                    "practice_points": st.get("practice_points"),
                    "train_points": stat_res.get("train_points"),
                    "reason": "all_at_practice_cap",
                }
            return {
                "trained": [],
                "practice_points": st.get("practice_points"),
                "reason": "all_at_practice_cap",
            }

        if (not to_train) or self.is_skill_training_backed_off():
            if train_pts > 0 and not self.is_stat_training_backed_off():
                stat_res = await self.train_stats_at_trainer(mapper=mapper)
                return {
                    "trained": [],
                    "stats_trained": stat_res.get("trained", []),
                    "train_result": stat_res,
                    "practice_points": st.get("practice_points"),
                    "train_points": stat_res.get("train_points"),
                    "reason": "stats_only" if not to_train else str(stat_res.get("reason") or "skill_backed_off"),
                }
            return {
                "trained": [],
                "practice_points": st.get("practice_points"),
                "reason": "all_adept" if not to_train else "skill_training_backed_off",
            }

        clk = getattr(self.gate, "_clock", None)
        now_t = clk() if clk is not None else time.monotonic()

        trainer = await self.find_class_trainer(class_name=cls, from_room_key=st.get("room_key"))
        if trainer is None:
            self._skill_training_backoff_until = now_t + 120.0
            self._train_stats_backoff_until = now_t + 120.0
            self._defer_skills(
                to_train,
                char_name=cname,
                class_name=cls,
                reason="trainer_not_found",
                backoff_sec=120.0,
            )
            self.build_combat_rotation(class_name=cls)
            return {
                "trained": [],
                "deferred": [s["name"] for s in to_train],
                "practice_points": st.get("practice_points"),
                "reason": "trainer_not_found",
            }

        if st.get("room_key") != trainer.room_key:
            moved = await self.travel_to_trainer(trainer, mapper=mapper)
            if not moved:
                self._skill_training_backoff_until = now_t + 120.0
                self._train_stats_backoff_until = now_t + 120.0
                self._defer_skills(
                    to_train,
                    char_name=cname,
                    class_name=cls,
                    reason="travel_failed",
                    backoff_sec=120.0,
                )
                self.build_combat_rotation(class_name=cls)
                return {
                    "trained": [],
                    "deferred": [s["name"] for s in to_train],
                    "practice_points": st.get("practice_points"),
                    "reason": "travel_failed",
                }

        # Query `practice` to read authoritative percentages + practice points at trainer
        try:
            pres = await self.gate.send(
                "practice",
                cooldown_key="skills:practice_list",
                respect_cooldown=False,
            )
            if pres.lines:
                joined_list = "\n".join(strip_ansi(l) for l in pres.lines)
                if PRACTICE_NO_TRAINER_RE.search(joined_list):
                    self._skill_training_backoff_until = now_t + 120.0
                    self._defer_skills(
                        to_train,
                        char_name=cname,
                        class_name=cls,
                        reason="trainer_absent_in_room",
                        backoff_sec=120.0,
                    )
                    self.build_combat_rotation(class_name=cls)
                    return {
                        "trained": [],
                        "deferred": [s["name"] for s in to_train],
                        "practice_points": st.get("practice_points"),
                        "reason": "trainer_absent_in_room",
                    }
                if pres.outcome == "ok":
                    self.parse_practice_output(
                        pres.lines,
                        class_name=cls,
                        char_name=cname,
                        authoritative=True,
                    )
        except FailedActionError:
            pass

        st_after = self.db.get_character_state()
        pts = st_after.get("practice_points")
        if pts is not None and int(pts) <= 0:
            stat_res = await self.train_stats_at_trainer(mapper=mapper) if int(st_after.get("train_points") or 0) > 0 else {}
            self.build_combat_rotation(class_name=cls)
            return {
                "trained": [],
                "stats_trained": stat_res.get("trained", []),
                "practice_points": 0,
                "train_points": st_after.get("train_points"),
                "reason": "no_practice_points",
            }

        to_train = self.get_untrained_unlocked_skills(class_name=cls, level=int(lvl), char_name=cname)
        trained_summary: list[dict[str, Any]] = []
        failed_skills: list[dict[str, str]] = []
        spent = 0

        for idx, sk in enumerate(to_train):
            sk_name = sk["name"]
            sk_low = sk_name.lower()
            adept = int(sk["adept_pct"])
            cur_pct = int(sk["current_pct"])
            safety_iters = 0
            trainer_missing_here = False

            while cur_pct < adept and spent < max_sessions_per_run and safety_iters < 20:
                safety_iters += 1
                st_loop = self.db.get_character_state()
                pts_now = st_loop.get("practice_points")
                if pts_now is not None and int(pts_now) <= 0:
                    break

                cd_key = f"skills:practice:{sk_low}"
                if self.gate.is_on_cooldown(cd_key):
                    break

                try:
                    self._last_practiced_skill = sk_name
                    res = await self.gate.send(f"practice {sk_low}", cooldown_key=cd_key)
                except FailedActionError as exc:
                    self.db.record_skill_practice_outcome(
                        char_name=cname,
                        class_name=cls,
                        skill_name=sk_name,
                        failed_reason=str(exc),
                        deferred_until_utc=self._now_utc() + 300.0,
                        skill_type=sk["type"],
                        unlocked_level=int(sk["level"]),
                        adept_pct=adept,
                        category=sk["category"],
                    )
                    failed_skills.append({"skill": sk_name, "reason": str(exc)})
                    break

                joined = "\n".join(strip_ansi(l) for l in (res.lines or []))
                now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._now_utc()))

                if PRACTICE_NO_TRAINER_RE.search(joined):
                    self.db.record_skill_practice_outcome(
                        char_name=cname,
                        class_name=cls,
                        skill_name=sk_name,
                        failed_reason="trainer_absent_in_room",
                        deferred_until_utc=self._now_utc() + 120.0,
                        skill_type=sk["type"],
                        unlocked_level=int(sk["level"]),
                        adept_pct=adept,
                        category=sk["category"],
                    )
                    failed_skills.append({"skill": sk_name, "reason": "trainer_absent_in_room"})
                    trainer_missing_here = True
                    break

                if PRACTICE_NO_SESSIONS_RE.search(joined):
                    self.db.update_character_vitals(practice_points=0)
                    pts = 0
                    break

                if PRACTICE_FAILED_RE.search(joined) or (res.outcome != "ok" and not PRACTICE_ADEPT_MSG_RE.search(joined) and not PRACTICE_TRAINER_CAP_RE.search(joined)):
                    reason_msg = (res.failure_reason or joined or "practice_failed").strip()[:160]
                    self.db.record_skill_practice_outcome(
                        char_name=cname,
                        class_name=cls,
                        skill_name=sk_name,
                        failed_reason=reason_msg,
                        deferred_until_utc=self._now_utc() + 300.0,
                        skill_type=sk["type"],
                        unlocked_level=int(sk["level"]),
                        adept_pct=adept,
                        category=sk["category"],
                    )
                    failed_skills.append({"skill": sk_name, "reason": reason_msg})
                    break

                cap_msg_seen = bool(
                    PRACTICE_TRAINER_CAP_RE.search(joined)
                    or (PRACTICE_ADEPT_MSG_RE.search(joined) and 0 < cur_pct < adept)
                )
                gain_msg_seen = bool(
                    PRACTICE_GAIN_RE.search(joined)
                    or "you practice " in joined.lower()
                )
                if PRACTICE_ADEPT_MSG_RE.search(joined) and cur_pct >= adept and not gain_msg_seen:
                    cur_pct = max(cur_pct, adept)
                    self.db.upsert_character_skill(
                        char_name=cname,
                        class_name=cls,
                        skill_type=sk["type"],
                        skill_name=sk_name,
                        unlocked_level=sk["level"],
                        current_pct=cur_pct,
                        adept_pct=adept,
                        category=sk["category"],
                        practice_verified=True,
                        last_verified_at=now_iso,
                        clear_deferral=True,
                    )
                    break
                if cap_msg_seen and not gain_msg_seen:
                    self.db.mark_skill_trainer_capped(
                        char_name=cname,
                        class_name=cls,
                        skill_name=sk_name,
                        cap_pct=cur_pct,
                        skill_type=sk["type"],
                        unlocked_level=sk["level"],
                        adept_pct=adept,
                        category=sk["category"],
                    )
                    break

                if PRACTICE_ADEPT_MSG_RE.search(joined) and cur_pct > 0 and not cap_msg_seen:
                    cur_pct = max(cur_pct, adept)
                    self.db.upsert_character_skill(
                        char_name=cname,
                        class_name=cls,
                        skill_type=sk["type"],
                        skill_name=sk_name,
                        unlocked_level=sk["level"],
                        current_pct=cur_pct,
                        adept_pct=adept,
                        category=sk["category"],
                        practice_verified=True,
                        last_verified_at=now_iso,
                        clear_deferral=True,
                    )
                    break

                # Parse explicit new percentage or practice gain line from ACTUAL game output
                parsed_resp = self.parse_practice_output(
                    res.lines, class_name=cls, char_name=cname, authoritative=False
                )
                verified_pct: Optional[int] = None
                if sk_low in parsed_resp["skills"]:
                    verified_pct = int(parsed_resp["skills"][sk_low])
                else:
                    m_gain = PRACTICE_GAIN_RE.search(joined)
                    if m_gain and m_gain.group(2):
                        verified_pct = int(m_gain.group(2))
                        self.db.upsert_character_skill(
                            char_name=cname,
                            class_name=cls,
                            skill_type=sk["type"],
                            skill_name=sk_name,
                            unlocked_level=sk["level"],
                            current_pct=verified_pct,
                            adept_pct=adept,
                            category=sk["category"],
                            overwrite_pct=True,
                            practice_verified=True,
                            last_practiced_at=now_iso,
                            last_verified_at=now_iso,
                            clear_deferral=True,
                        )
                    elif m_gain or "you practice" in joined.lower():
                        # MUD omitted explicit % on `practice <skill>`: query `practice` to verify real %!
                        try:
                            vres = await self.gate.send(
                                "practice",
                                cooldown_key=f"skills:practice_verify:{sk_low}:{safety_iters}",
                                respect_cooldown=False,
                            )
                            if vres.outcome == "ok" and vres.lines:
                                vparsed = self.parse_practice_output(
                                    vres.lines,
                                    class_name=cls,
                                    char_name=cname,
                                    authoritative=True,
                                )
                                if sk_low in vparsed["skills"]:
                                    verified_pct = int(vparsed["skills"][sk_low])
                                else:
                                    verified_pct = self.db.get_character_skill_pct(cname, cls, sk_low)
                                if vparsed["practice_points"] is not None:
                                    parsed_resp["practice_points"] = vparsed["practice_points"]
                        except FailedActionError:
                            verified_pct = None
                    else:
                        reason_msg = (joined or "unrecognized_practice_reply").strip()[:160]
                        self.db.record_skill_practice_outcome(
                            char_name=cname,
                            class_name=cls,
                            skill_name=sk_name,
                            failed_reason=reason_msg,
                            deferred_until_utc=self._now_utc() + 300.0,
                            skill_type=sk["type"],
                            unlocked_level=int(sk["level"]),
                            adept_pct=adept,
                            category=sk["category"],
                        )
                        failed_skills.append({"skill": sk_name, "reason": reason_msg})
                        break

                if verified_pct is None or verified_pct <= cur_pct:
                    # Never fabricate an increase if game output did not verify a gain
                    self.db.record_skill_practice_outcome(
                        char_name=cname,
                        class_name=cls,
                        skill_name=sk_name,
                        failed_reason="practice_pct_unverified_or_no_gain",
                        deferred_until_utc=self._now_utc() + 180.0,
                        skill_type=sk["type"],
                        unlocked_level=int(sk["level"]),
                        adept_pct=adept,
                        category=sk["category"],
                        practiced_now=False,
                    )
                    failed_skills.append({"skill": sk_name, "reason": "practice_pct_unverified_or_no_gain"})
                    break

                cur_pct = verified_pct
                self.db.record_skill_practice_outcome(
                    char_name=cname,
                    class_name=cls,
                    skill_name=sk_name,
                    current_pct=cur_pct,
                    practice_verified=True,
                    skill_type=sk["type"],
                    unlocked_level=int(sk["level"]),
                    adept_pct=adept,
                    category=sk["category"],
                    practiced_now=True,
                    clear_deferral=True,
                )
                spent += 1

                if parsed_resp["practice_points"] is not None:
                    pts = parsed_resp["practice_points"]
                elif pts is not None:
                    pts = max(0, int(pts) - 1)
                    self.db.update_character_vitals(practice_points=pts)

                trained_summary.append(
                    {
                        "skill": sk_name,
                        "category": sk["category"],
                        "pct": cur_pct,
                        "adept_pct": adept,
                        "verified": True,
                        "trainer_capped": cap_msg_seen,
                    }
                )
                if cap_msg_seen:
                    self.db.mark_skill_trainer_capped(
                        char_name=cname,
                        class_name=cls,
                        skill_name=sk_name,
                        cap_pct=cur_pct,
                        skill_type=sk["type"],
                        unlocked_level=sk["level"],
                        adept_pct=adept,
                        category=sk["category"],
                    )
                    break

            if trainer_missing_here:
                remaining_skills = to_train[idx + 1 :]
                if remaining_skills:
                    self._defer_skills(
                        remaining_skills,
                        char_name=cname,
                        class_name=cls,
                        reason="trainer_absent_in_room",
                        backoff_sec=120.0,
                    )
                self._skill_training_backoff_until = now_t + 120.0
                break
            if pts is not None and int(pts) <= 0:
                break

        stat_res: dict[str, Any] = {}
        if int(self.db.get_character_state().get("train_points") or 0) > 0 and not trainer_missing_here:
            stat_res = await self.train_stats_at_trainer(mapper=mapper)

        # Auto re-plan combat rotation whenever training completes
        if trained_summary:
            self._skill_training_backoff_until = 0.0
        elif self.get_untrained_unlocked_skills(class_name=cls, level=int(lvl), char_name=cname):
            self._skill_training_backoff_until = now_t + 120.0

        self.build_combat_rotation(class_name=cls)
        hub = getattr(self, "integration", None)
        if hub is not None and hasattr(hub, "emit"):
            if trained_summary:
                try:
                    hub.emit(
                        "skill_unlocked",
                        {
                            "level": int(lvl),
                            "trained": [t["skill"] for t in trained_summary],
                            "count": len(trained_summary),
                        },
                        source="skills.train_unlocked_skills",
                    )
                except Exception:
                    pass
            if trained_summary or stat_res.get("trained"):
                try:
                    hub.emit(
                        "practice_synced",
                        {
                            "trained_count": len(trained_summary),
                            "stats_trained_count": len(stat_res.get("trained", [])),
                            "practice_points": self.db.get_character_state().get("practice_points"),
                            "train_points": self.db.get_character_state().get("train_points"),
                        },
                        source="skills.train_unlocked_skills",
                    )
                except Exception:
                    pass
        reason_out = "ok"
        if not trained_summary and any(f.get("reason") == "trainer_absent_in_room" for f in failed_skills):
            reason_out = "trainer_absent_in_room"
        elif not trained_summary and not failed_skills and pts is not None and int(pts) <= 0:
            reason_out = "no_practice_points"
        elif failed_skills:
            reason_out = "partial_or_deferred"
        return {
            "trained": trained_summary,
            "failed": failed_skills,
            "stats_trained": stat_res.get("trained", []),
            "trainer_room": trainer.room_key,
            "practice_points": self.db.get_character_state().get("practice_points"),
            "train_points": self.db.get_character_state().get("train_points"),
            "reason": reason_out,
        }

    def assess_skill_progression(
        self, player_state: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Return a complete assessment of unlocked skills, untrained candidates, points, and trainer readiness."""
        st = player_state or self.db.get_character_state()
        cls = st.get("class_name")
        cname = st.get("char_name") or "Player"
        lvl = int(st.get("level") or 1)
        prac = int(st.get("practice_points") or 0)
        trains = int(st.get("train_points") or 0)
        unlocked = (
            self.get_unlocked_skills_for_character(class_name=cls, level=lvl, char_name=cname)
            if cls
            else []
        )
        untrained = (
            self.get_untrained_unlocked_skills(
                class_name=cls,
                level=lvl,
                char_name=cname,
                respect_practice_cap=True,
            )
            if cls
            else []
        )
        now_t = self._now_utc()
        backoff_active = now_t < float(getattr(self, "_skill_training_backoff_until", 0.0) or 0.0)
        return {
            "class_name": cls,
            "level": lvl,
            "practice_points": prac,
            "train_points": trains,
            "unlocked_count": len(unlocked),
            "untrained_count": len(untrained),
            "untrained_skills": [s.get("name") for s in untrained],
            "needs_skill_training": bool(prac > 0 and untrained and not backoff_active),
            "needs_stat_training": bool(trains > 0),
            "backoff_active": backoff_active,
        }

    # ------------------------------------------------------------------
    # 4. Log replay for level-up / newly unlocked skills -> trainer
    # ------------------------------------------------------------------
    async def handle_game_lines_and_train(
        self,
        lines: list[str],
        *,
        mapper: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Replay or process live lines; when a level-up or new skill unlock occurs, travel & train."""
        triggered = False
        new_level: Optional[int] = None
        for raw in lines:
            clean = strip_ansi(raw).strip()
            m_lvl = LEVEL_UP_RE.search(clean)
            if m_lvl:
                triggered = True
                lvl_str = m_lvl.group(1) or m_lvl.group(2)
                if not lvl_str:
                    m_num = re.search(r"\blevel\s+(\d+)\b", clean, re.IGNORECASE)
                    if m_num:
                        lvl_str = m_num.group(1)
                if lvl_str:
                    new_level = int(lvl_str)
            elif "learned" in clean.lower() or "gain access to" in clean.lower():
                triggered = True

        st = self.db.get_character_state()
        leveled_up = False
        if new_level is not None and (st.get("level") is None or new_level > int(st["level"])):
            self.db.update_character_vitals(level=new_level)
            triggered = True
            leveled_up = True

        if leveled_up and int(st.get("practice_points") or 0) <= 0:
            # Level-up grants class practice points even if line omitted exact count; clear stale 0
            self.db.conn.execute("UPDATE character_state SET practice_points = NULL WHERE id = 1")
            self.db.conn.commit()

        untrained = self.get_untrained_unlocked_skills()
        if not triggered and not untrained:
            return {"triggered": False, "trained": []}

        res = await self.train_unlocked_skills(mapper=mapper)
        return {"triggered": True, **res}

    # ------------------------------------------------------------------
    # 5. Per-class combat rotation from combat_logs + Vampire/Demon bp guard
    # ------------------------------------------------------------------
    def _estimate_skill_cost(self, skill_name: str, skill_type: str) -> int:
        if skill_type.lower() == "weapon" or skill_name.lower() in {"kill", "kick", "bash", "backstab", "trip", "disarm"}:
            return 0
        body = self.db.get_help_topic_body(skill_name)
        if body:
            m = MANA_COST_HELP_RE.search(body)
            if m:
                return int(m.group(1))
        # Reasonable conservative default for spells when help cost not explicit
        if skill_type.lower() == "spell":
            return 15
        return 0

    def _compute_combat_log_skill_stats(self, class_name: str) -> dict[str, dict[str, float]]:
        agg: dict[str, dict[str, float]] = {}

        # Prefer Phase 2C combat_rounds + combat_round_events + mob_encounters, excluding confounded rounds
        round_rows = self.db.conn.execute(
            """
            SELECT cr.id AS round_id, cr.encounter_id, cr.round_num, cr.res_delta,
                   cr.explicit_outgoing_dmg, cr.confounded, cr.duration_sec, cr.event_counts_json,
                   me.outcome AS encounter_outcome, me.duration_sec AS encounter_duration_sec
            FROM combat_rounds cr
            LEFT JOIN mob_encounters me ON me.id = cr.encounter_id
            ORDER BY cr.id DESC LIMIT 500
            """
        ).fetchall()

        if round_rows:
            round_ids = [int(r["round_id"]) for r in round_rows]
            placeholders = ",".join("?" for _ in round_ids)
            evt_rows = self.db.conn.execute(
                f"""
                SELECT round_id, category, event_kind, attack, verb, amount, amount_known, extra_json
                FROM combat_round_events
                WHERE round_id IN ({placeholders})
                ORDER BY id ASC
                """,
                tuple(round_ids),
            ).fetchall()
            events_by_round: dict[int, list[dict[str, Any]]] = {}
            for er in evt_rows:
                rid = int(er["round_id"])
                events_by_round.setdefault(rid, []).append(dict(er))

            for r in round_rows:
                rid = int(r["round_id"])
                if int(r["confounded"] or 0) == 1:
                    continue
                evts = events_by_round.get(rid, [])
                if not evts:
                    continue
                res_delta = int(r["res_delta"] or 0)
                res_used = float(max(0, -res_delta))
                ttk = float(r["duration_sec"] or r["encounter_duration_sec"] or 0.0)
                won = 1.0 if str(r["encounter_outcome"] or "").lower() == "victory" else 0.0

                dealt_skills: list[tuple[str, float]] = []
                for ev in evts:
                    cat = str(ev.get("category") or "")
                    ekind = str(ev.get("event_kind") or "")
                    atk_raw = str(ev.get("attack") or "").strip().lower()
                    if atk_raw:
                        sk = (
                            self._extract_skill_name_from_cmd(atk_raw)
                            if atk_raw.startswith(("cast ", "c "))
                            else atk_raw
                        )
                    else:
                        cmd_raw = ""
                        if ev.get("extra_json"):
                            try:
                                ex_d = json.loads(ev["extra_json"])
                                cmd_raw = ex_d.get("command") or ex_d.get("skill") or ""
                            except Exception:
                                cmd_raw = ""
                        if not cmd_raw and ev.get("verb"):
                            cmd_raw = str(ev["verb"])
                        sk = self._extract_skill_name_from_cmd(str(cmd_raw or "kill"))

                    if cat == "skill_failure" or ekind == "skill_failure":
                        rec = agg.setdefault(
                            sk, {"dmg_per_res": 0.0, "samples": 0.0, "fails": 0.0, "ttk_sum": 0.0}
                        )
                        rec["fails"] += 1.0
                    elif cat == "player_damage_dealt" or ekind == "outgoing":
                        amt = (
                            float(ev["amount"])
                            if (int(ev.get("amount_known") or 0) == 1 and ev.get("amount") is not None)
                            else 1.0
                        )
                        dealt_skills.append((sk, amt))

                if not dealt_skills:
                    continue
                explicit_out = r["explicit_outgoing_dmg"]
                total_dealt_amt = (
                    float(explicit_out)
                    if explicit_out is not None
                    else sum(a for _, a in dealt_skills)
                )
                per_act_res = res_used / len(dealt_skills) if res_used > 0 else 1.0
                dmg_eff = (total_dealt_amt + won) / max(1.0, per_act_res * len(dealt_skills))
                for sk, _ in dealt_skills:
                    rec = agg.setdefault(
                        sk, {"dmg_per_res": 0.0, "samples": 0.0, "fails": 0.0, "ttk_sum": 0.0}
                    )
                    rec["dmg_per_res"] += dmg_eff
                    rec["samples"] += 1.0
                    rec["ttk_sum"] += ttk
        else:
            rows = self.db.get_combat_logs(limit=200)
            for row in rows:
                try:
                    actions = json.loads(row.get("actions_json") or "[]")
                except json.JSONDecodeError:
                    actions = []
                if not actions:
                    continue
                dmg = float(row.get("damage_dealt_events") or 0)
                res_used = float(row.get("resource_used") or 0)
                ttk = float(row.get("time_to_kill_sec") or 0.0)
                won = 1.0 if row.get("result") == "victory" else 0.0

                valid_actions = [a for a in actions if not str(a).startswith("FAILED:")]
                failed_actions = [str(a) for a in actions if str(a).startswith("FAILED:")]

                for fa in failed_actions:
                    sk = self._extract_skill_name_from_cmd(fa.replace("FAILED:", "").split("(")[0])
                    rec = agg.setdefault(
                        sk, {"dmg_per_res": 0.0, "samples": 0.0, "fails": 0.0, "ttk_sum": 0.0}
                    )
                    rec["fails"] += 1.0

                if not valid_actions:
                    continue
                per_act_res = res_used / len(valid_actions) if res_used > 0 else 1.0
                dmg_eff = (dmg + won) / max(1.0, per_act_res * len(valid_actions))
                for act in valid_actions:
                    sk = self._extract_skill_name_from_cmd(str(act))
                    rec = agg.setdefault(
                        sk, {"dmg_per_res": 0.0, "samples": 0.0, "fails": 0.0, "ttk_sum": 0.0}
                    )
                    rec["dmg_per_res"] += dmg_eff
                    rec["samples"] += 1.0
                    rec["ttk_sum"] += ttk

        # Merge persistent skill_performance scores
        for sp in self.db.get_skill_performance(class_name):
            sk = sp["skill_name"].lower()
            rec = agg.setdefault(sk, {"dmg_per_res": 0.0, "samples": 0.0, "fails": 0.0, "ttk_sum": 0.0})
            rec["priority_score"] = float(sp["priority_score"])
        return agg

    @staticmethod
    def _extract_skill_name_from_cmd(cmd: str) -> str:
        c = cmd.strip().lower()
        m = re.match(r"cast\s+'([^']+)'", c)
        if m:
            return m.group(1).strip()
        m2 = re.match(r"cast\s+(\S+)", c)
        if m2:
            return m2.group(1).strip()
        return c.split()[0] if c else "kill"

    def _is_tactical_skill_help_verified(self, skill_name: str) -> bool:
        body = self.db.get_help_topic_body(skill_name)
        if not body:
            cap = self.db.get_command_capture(f"help {skill_name}")
            if cap:
                body = cap.get("plain_text")
        return bool(body and body.strip() and "no help on that word" not in body.lower())

    def build_combat_rotation(
        self,
        *,
        class_name: Optional[str] = None,
        available_resource: Optional[int] = None,
        target_mob: Optional[str] = None,
        in_combat: Optional[bool] = None,
        equipped_weapon_type: Optional[str] = None,
    ) -> CombatRotationPlan:
        st = self.db.get_character_state()
        cls = class_name or st.get("class_name") or "Warrior"
        lvl = int(st.get("level") or 100)
        res_cur = available_resource if available_resource is not None else st.get("resource_cur")

        unlocked = self.get_unlocked_skills_for_character(class_name=cls, level=lvl)
        perf_stats = self._compute_combat_log_skill_stats(cls)
        uses_bp = self.survival.uses_blood_points()

        pre_buffs: list[str] = []
        heals: list[str] = []
        scored_combat: list[tuple[float, CombatActionSpec]] = []
        excluded_bp: list[str] = []
        excluded_immunity: list[str] = []
        excluded_unpractised: list[str] = []

        eff_wtype = (
            equipped_weapon_type
            if equipped_weapon_type is not None
            else self.db.get_kv("equipped_weapon_type")
        )
        eff_wtype_low = str(eff_wtype or "").strip().lower()

        low_bp_active = bool(self.blood is not None and self.blood.is_low_bp() and available_resource is None)
        for sk in unlocked:
            name = sk["name"].strip()
            low = name.lower()
            sk_type = sk["type"]

            # Strictly exclude any ability whose actual practice percentage is 0% (unlearned/unpractised)
            if int(sk.get("current_pct") or 0) <= 0:
                excluded_unpractised.append(name)
                continue

            cost = self._estimate_skill_cost(name, sk_type)

            # NEVER put Mudlet alias `tae` or initiate-only `taedium vitae` in mid-fight combat rotation
            if low == "tae" or "taedium" in low:
                continue

            # Exclude non-offensive utility skills (`rescue`, `steal`, `hide`, `sneak`, etc.)
            if low in EXCLUDED_MOB_ROTATION_SKILLS:
                continue

            is_blood_gain = low in {"feed", "absorb", "drain", "siphon", "bloodlet"}

            # Enforce Vampire/Demon bp buffer & low-bp mode strictly on the planned rotation!
            if uses_bp and cost > 0 and not is_blood_gain:
                if low_bp_active:
                    excluded_bp.append(name)
                    continue
                if res_cur is not None:
                    if (int(res_cur) - cost) <= self.survival.bp_safety_buffer:
                        excluded_bp.append(name)
                        continue
                else:
                    ok_bp, _ = self.survival.can_spend_bp(cost)
                    if not ok_bp:
                        excluded_bp.append(name)
                        continue

            if low in PRE_COMBAT_BUFF_SKILLS:
                cmd = f"cast '{name}'" if sk_type.lower() == "spell" else name
                pre_buffs.append(cmd)
                continue

            if low in HEAL_RECOVERY_SKILLS:
                cmd = f"cast '{name}'" if sk_type.lower() == "spell" else name
                heals.append(cmd)
                continue

            # Offensive combat skill or spell
            if sk_type.lower() in ("spell", "skill") and (
                low in COMBAT_CRITICAL_SKILLS or sk["category"] == "combat"
            ):
                # Passive melee procs are not actively invoked as attack commands
                if low in {"second attack", "third attack", "fourth attack", "fifth attack", "enhanced damage", "dodge", "parry", "shield block", "dual wield", "grip"}:
                    continue

                # Tactical active combat skills & openers must have verified `help <skill>` documentation
                if low in VERIFIED_COMBAT_TACTICAL_SKILLS and not self._is_tactical_skill_help_verified(low):
                    continue

                req_ooc = False
                req_ic = False
                req_pierce = False
                if low == "backstab":
                    if in_combat is True:
                        continue
                    if eff_wtype is not None and eff_wtype_low not in PIERCE_WEAPON_TYPES:
                        continue
                    req_ooc = True
                    req_pierce = True
                elif low == "circle":
                    if in_combat is False:
                        continue
                    req_ic = True

                # Skip spells / damage types recorded in mob_immunities for target_mob
                if target_mob and self.db.is_mob_immune_to(
                    target_mob,
                    name,
                    help_body=self.db.get_help_topic_body(name),
                ):
                    excluded_immunity.append(name)
                    continue

                p = perf_stats.get(low, {})
                base_eff = float(p.get("priority_score", 1.0))
                if p.get("samples", 0.0) > 0:
                    avg_eff = p["dmg_per_res"] / p["samples"]
                    base_eff = max(0.05, base_eff * 0.5 + avg_eff)
                # Slightly favor higher-level newly unlocked combat skills when unbenchmarked
                if p.get("samples", 0.0) == 0:
                    base_eff += (sk["level"] / 100.0) + (1.0 / max(1, cost))
                if low == "pummel":
                    unlocked_set = {u["name"].strip().lower() for u in unlocked}
                    base_eff *= self.get_tactical_practice_weight("pummel", lvl, unlocked_set)
                if low == "backstab":
                    base_eff += 5.0
                elif low == "circle":
                    base_eff += 3.0

                if self.world_intel is not None and hasattr(self.world_intel, "get_verified_discovery_fact"):
                    try:
                        for f_field, delta in (("xp_efficiency", 1.5), ("damage_tier", 1.0), ("fizzle_rate", -1.5)):
                            vf = self.world_intel.get_verified_discovery_fact("spell", low, f_field)
                            if (
                                vf
                                and vf.get("status") in ("validated", "context-dependent")
                                and vf.get("provenance") != "player_supplied"
                            ):
                                if f_field == "fizzle_rate":
                                    try:
                                        if float(json.loads(vf.get("fact_value_json") or "0")) > 0.25:
                                            base_eff = max(0.05, base_eff + delta)
                                    except Exception:
                                        pass
                                else:
                                    base_eff = max(0.05, base_eff + delta)
                    except Exception:
                        pass

                cmd_tmpl = f"cast '{name}' {{target}}" if sk_type.lower() == "spell" else f"{name} {{target}}"
                spec = CombatActionSpec(
                    command_template=cmd_tmpl,
                    cooldown_key=re.sub(r"\s+", "_", low),
                    resource_cost=cost,
                    requires_bp_safe=True,
                    requires_in_combat=req_ic,
                    requires_out_of_combat=req_ooc,
                    requires_pierce_weapon=req_pierce,
                    skill_name=low,
                    min_pos=sk.get("min_pos"),
                    required_style=sk.get("required_style"),
                )
                scored_combat.append((base_eff, spec))

        scored_combat.sort(key=lambda pair: pair[0], reverse=True)
        combat_actions = [spec for _, spec in scored_combat]

        # Always include basic zero-cost melee fallback at the end of the rotation
        combat_actions.append(
            CombatActionSpec(
                command_template="kill {target}",
                cooldown_key="kill",
                resource_cost=0,
                requires_bp_safe=False,
                skill_name="kill",
            )
        )

        plan = CombatRotationPlan(
            class_name=cls,
            pre_combat_buffs=pre_buffs,
            combat_actions=combat_actions,
            heal_actions=heals,
            excluded_for_bp=excluded_bp,
            excluded_for_immunity=excluded_immunity,
            excluded_unpractised=excluded_unpractised,
            notes=(
                f"level={lvl}, uses_bp={uses_bp}, excluded_bp={len(excluded_bp)}, "
                f"excluded_immunity={len(excluded_immunity)}, excluded_unpractised={len(excluded_unpractised)}"
            ),
        )
        self.db.set_kv(
            f"combat_rotation:{cls.lower()}",
            {
                "class_name": cls,
                "pre_combat_buffs": pre_buffs,
                "combat_actions": [
                    {
                        "command_template": s.command_template,
                        "cooldown_key": s.cooldown_key,
                        "resource_cost": s.resource_cost,
                        "requires_bp_safe": s.requires_bp_safe,
                        "requires_in_combat": s.requires_in_combat,
                        "requires_out_of_combat": s.requires_out_of_combat,
                        "requires_pierce_weapon": s.requires_pierce_weapon,
                        "min_pos": s.min_pos,
                        "required_style": s.required_style,
                    }
                    for s in combat_actions
                ],
                "heal_actions": heals,
                "excluded_for_bp": excluded_bp,
                "excluded_for_immunity": excluded_immunity,
                "excluded_unpractised": excluded_unpractised,
            },
        )
        return plan

    # ------------------------------------------------------------------
    # 6. Post-fight priority update (TTK, resource waste, XP, repeat-kill penalty)
    # ------------------------------------------------------------------
    def record_post_fight(
        self,
        *,
        mob_name: str,
        actions: list[str],
        damage_dealt_events: int,
        damage_taken: int,
        resource_used: int,
        time_to_kill_sec: float,
        xp_gained: int,
        result: str,
        xp_penalty_detected: bool = False,
        class_name: Optional[str] = None,
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        cls = (class_name or st.get("class_name") or "Warrior").strip()
        existing_perf = {
            r["skill_name"].lower(): r for r in self.db.get_skill_performance(cls)
        }

        won = 1 if result == "victory" else 0
        ttk = max(0.25, float(time_to_kill_sec))
        dmg_per_res = float(max(1, damage_dealt_events)) / float(max(1, resource_used))
        ttk_bonus = 5.0 / (ttk + 1.0)
        xp_factor = 0.65 if xp_penalty_detected else (1.15 if xp_gained > 0 else 0.9)

        updated_skills: list[str] = []
        valid_count = max(1, sum(1 for a in actions if not str(a).startswith("FAILED:")))
        per_action_res = int(resource_used // valid_count)

        for raw_act in actions:
            act_str = str(raw_act)
            is_fail = act_str.startswith("FAILED:")
            cmd_part = act_str.replace("FAILED:", "").split("(")[0].strip()
            sk = self._extract_skill_name_from_cmd(cmd_part)
            if not sk:
                continue

            prev_row = existing_perf.get(sk)
            prev_score = float(prev_row["priority_score"]) if prev_row else 1.0

            # Resource waste: failed action or high resource spent with low damage output
            waste = 1 if (is_fail or (resource_used >= 30 and damage_dealt_events <= 1)) else 0
            delta_score = (dmg_per_res + ttk_bonus) * xp_factor
            if is_fail or waste:
                delta_score *= 0.5

            new_score = max(0.05, round((prev_score * 0.6) + (delta_score * 0.4), 4))

            self.db.upsert_skill_performance(
                class_name=cls,
                skill_name=sk,
                uses_delta=1,
                wins_delta=won if not is_fail else 0,
                fails_delta=1 if is_fail else 0,
                damage_events_delta=damage_dealt_events if not is_fail else 0,
                resource_used_delta=per_action_res if not is_fail else 0,
                ttk_delta=ttk,
                xp_delta=xp_gained if not is_fail else 0,
                waste_delta=waste,
                priority_score=new_score,
            )
            updated_skills.append(sk)

        # Re-plan rotation immediately after fight priority updates
        plan = self.build_combat_rotation(class_name=cls)
        if xp_penalty_detected:
            self.db.set_kv("variety_cycle_recommended_for", mob_name)

        return {
            "updated_skills": list(dict.fromkeys(updated_skills)),
            "xp_penalty_detected": xp_penalty_detected,
            "rotation_head": plan.combat_actions[0].command_template if plan.combat_actions else None,
        }


VALID_DOD_SLIST_CLASSES: frozenset[str] = frozenset(
    {
        "mage",
        "cleric",
        "thief",
        "warrior",
        "vampire",
        "druid",
        "ranger",
        "augurer",
        "paladin",
        "assassin",
        "demon",
        "angel",
        "psionicist",
    }
)


def import_slist_capture(
    db: BotDatabase,
    *,
    capture_path: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Import the complete 13-class DoD SLIST capture atomically with respect to coverage."""
    path = (
        Path(capture_path)
        if capture_path is not None
        else Path(__file__).resolve().parent.parent / "2026-12-20#23-05-18.txt"
    )
    expected_classes = set(VALID_DOD_SLIST_CLASSES)
    if not path.is_file():
        return {
            "imported": False, "complete": False, "reason": "file_missing",
            "path": str(path), "classes": {}, "expected_classes": sorted(expected_classes),
            "missing_classes": sorted(expected_classes), "skipped_typos": [],
        }

    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    cmd_re = re.compile(r"^\\s*slist\\s+([A-Za-z]+)\\s*$", re.IGNORECASE)
    starts: list[tuple[str, int]] = []
    for i, ln in enumerate(lines):
        m = cmd_re.match(strip_ansi(ln))
        if m:
            starts.append((m.group(1).strip().lower(), i + 1))

    parsed: dict[str, list[dict[str, Any]]] = {}
    skipped_typos: list[str] = []
    duplicate_classes: list[str] = []
    for idx, (cls_raw, s_line) in enumerate(starts):
        e_line = (starts[idx + 1][1] - 1) if idx + 1 < len(starts) else len(lines)
        if cls_raw not in expected_classes:
            skipped_typos.append(cls_raw)
            continue
        cls_canon = cls_raw.title()
        entries, _unknown = parse_slist_block(cls_canon, lines[s_line:e_line])
        if cls_canon in parsed:
            duplicate_classes.append(cls_canon)
            parsed[cls_canon].extend(entries)
        else:
            parsed[cls_canon] = entries

    missing_classes = sorted(expected_classes - {name.lower() for name in parsed})
    empty_classes = sorted(name for name, entries in parsed.items() if not entries)
    imported_counts = {name: len(entries) for name, entries in sorted(parsed.items())}
    total_entries = sum(imported_counts.values())
    if missing_classes or empty_classes or duplicate_classes:
        return {
            "imported": False,
            "complete": False,
            "reason": "incomplete_class_coverage",
            "path": str(path),
            "classes": imported_counts,
            "expected_classes": sorted(expected_classes),
            "missing_classes": missing_classes,
            "empty_classes": empty_classes,
            "duplicate_classes": sorted(set(duplicate_classes)),
            "total_entries": 0,
            "skipped_typos": skipped_typos,
        }

    # Do not write or mark the source imported until every expected class has a
    # non-empty, parseable SLIST section. A partial capture must remain retryable.
    for cls_canon, entries in parsed.items():
        cls_raw = cls_canon.lower()
        for ent in entries:
            db.upsert_skill(
                cls_canon,
                str(ent["type"]),
                int(ent["level"]),
                str(ent["name"]),
                int(ent["adept_pct"]),
            )
        db.set_kv(f"slist_captured:{cls_raw}", True)

    db.conn.commit()
    return {
        "imported": True,
        "complete": True,
        "path": str(path),
        "classes": imported_counts,
        "expected_classes": sorted(expected_classes),
        "missing_classes": [],
        "empty_classes": [],
        "duplicate_classes": [],
        "total_entries": total_entries,
        "skipped_typos": skipped_typos,
    }
