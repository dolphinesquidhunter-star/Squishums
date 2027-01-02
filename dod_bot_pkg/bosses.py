"""Boss & Hard-Content Engine for Dawn of Demise (Python 3.10+ stdlib only).

Implements Part 2:
1. Per-mob danger model combining `consider` text, mob level vs player level,
   `quest_catalog` Mobiles/Overall ratings, observed per-round incoming damage,
   largest single-round HP drop (`max_burst`), special attack lines, and past
   outcomes (deaths, flees).
2. Scouting unknown strong mobs (`consider` via CommandGate first; rounds 1-2
   observed burst budget check -> emergency flee).
3. Comprehensive boss readiness check (HP >= 3*expected_burst, resource/bp
   buffer, pre-combat buffs, healing available, known flee path, ~15m corpse-run
   cost known) -> logs reasons and redirects planner to gear/levelling if not ready.
4. Dynamic flee threshold: `flee_hp = min(0.80, max(0.35, 2.0 * max_burst / max_hp))`,
   healing first when heal available and burst allows, otherwise fleeing.
5. `boss_fights` history and retry policy: NEVER retry within 15 minutes of a loss;
   only retry after readiness improved (level, max HP, gear score) or N hours.
6. Identified-only consumables (healing/buff potions & scrolls) with count tracking.
7. Marks killer-boss rooms as dangerous in the mapper unless readiness passes.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import (
    BotDatabase,
    encounter_comparability_weight,
    parse_utc_iso_any as _parse_utc_iso,
    valid_utc_epoch as _valid_utc_epoch,
)
from dod_bot_pkg.mapper import find_shortest_path
from dod_bot_pkg.parser import is_non_mob_entity, strip_ansi
from dod_bot_pkg.skills import HEAL_RECOVERY_SKILLS, PRE_COMBAT_BUFF_SKILLS
from dod_bot_pkg.survival import SurvivalPlanner

logger = logging.getLogger("dod_bosses")

_UTC_EPOCH_FLOOR: float = 1_000_000_000.0
_FAKE_UTC_OFFSET: float = 1_700_000_000.0
HIT_MARGIN: float = 2.5  # Cartobot one-round lethal burst margin (avoid_hit * 2.5)

# Consider tiers ordered from weakest to deadliest
CONSIDER_TIERS: tuple[tuple[str, float, bool, tuple[str, ...]], ...] = (
    (
        "trivial",
        0.2,
        False,
        (
            "kill it with a needle",
            "kill him with a needle",
            "kill her with a needle",
            "with a needle",
            "easy fight",
            "easy kill",
            "walk in the park",
            "no problem",
            "pathetic",
            "like an ant",
        ),
    ),
    (
        "easy",
        0.5,
        False,
        (
            "slightly weaker",
            "piece of cake",
            "lesser",
            "under your skill",
            "easy match",
            "easily defeat",
            "no match for you",
        ),
    ),
    (
        "even",
        1.0,
        False,
        (
            "perfect match",
            "fair fight",
            "even match",
            "evenly matched",
            "looks like you",
        ),
    ),
    (
        "tough",
        1.8,
        False,
        (
            "bit tough",
            "little luck",
            "challenge",
            "slightly stronger",
        ),
    ),
    (
        "far_stronger",
        3.5,
        True,
        (
            "lot tougher",
            "much tougher",
            "way out of your league",
            "out of your league",
            "you are no match",
            "built like a fortress",
            "kill you easily",
            "death would come swiftly",
            "you must be mad",
            "only be scratching",
            "tear you",
            "slaughter",
            "destroy you",
            "laughing at you",
            "madman",
        ),
    ),
)

SPECIAL_ATTACK_HINTS = (
    "breathes",
    "casts a",
    "casts '",
    "unleashes",
    "blasts you",
    "roars",
    "gaze",
    "venom",
    "poison",
    "acid",
    "frost",
    "lightning",
    "hellfire",
    "fireball",
    "devastat",
    "stuns you",
    "knocks you",
    "sweeps",
    "tail",
    "curse",
    "drains",
    "shrieks",
    "engulfs",
    "torments",
    "smashes the ground",
)

HEAL_EFFECT_KEYWORDS = (
    "heal",
    "cure light",
    "cure serious",
    "cure critical",
    "restore",
    "hitpoint",
    "hp",
    "refresh",
    "regenerate",
)

BUFF_EFFECT_KEYWORDS = (
    "armor",
    "bless",
    "sanctuary",
    "shield",
    "stone skin",
    "stoneskin",
    "giant strength",
    "strength",
    "haste",
    "frenzy",
    "fly",
    "detect invis",
    "detect hidden",
    "true sight",
    "fireshield",
    "iceshield",
    "shockshield",
    "invulnerability",
)


def compute_historical_kill_level(
    consider_base: Optional[int],
    *,
    wins: int = 0,
    flees: int = 0,
    deaths: int = 0,
    hitroll: Optional[int] = None,
    weapon_ratio: float = 1.0,
) -> Optional[int]:
    """Compute effective mob kill_level from baseline consider/mob level plus combat history and gear handicap."""
    if consider_base is None:
        return None
    base = int(consider_base)
    w = max(0, int(wins))
    f = max(0, int(flees))
    d = max(0, int(deaths))
    win_adj = -min(2, w // 3)
    flee_adj = 1 if (f > 0 and w < 2 * f) else 0
    death_adj = 2 * min(3, d)
    weak_hitroll = hitroll is not None and int(hitroll) < 5
    weak_weapon = float(weapon_ratio) < 0.60
    handicap = 2 if (weak_hitroll or weak_weapon) else 0
    return max(1, base + win_adj + flee_adj + death_adj + handicap)


@dataclass
class MobDangerAssessment:
    mob_name: str
    danger_score: float
    tier: str
    far_stronger: bool
    is_boss_or_hard: bool
    expected_burst: int
    avg_dpr: float
    mob_level: Optional[int]
    consider_text: Optional[str]
    special_attacks: list[str] = field(default_factory=list)
    deaths: int = 0
    flees: int = 0
    reasons: list[str] = field(default_factory=list)
    victories: int = 0
    confidence: float = 0.0
    smoothed_loss_rate: float = 0.0
    smoothed_death_rate: float = 0.0
    lifetime_deaths: int = 0
    lifetime_flees: int = 0
    lifetime_victories: int = 0
    excluded_stale_encounters: int = 0
    clean_burst_sample_count: int = 0
    confounded_burst_sample_count: int = 0
    clean_rounds_count: int = 0
    confounded_rounds_count: int = 0
    burst_measurement_confidence: str = "unmeasured"
    historical_kill_level: Optional[int] = None
    weak_gear_handicap: int = 0


class BossEngine:
    """Autonomous danger modeling, scouting, readiness gating, and boss survival engine."""

    POST_LOSS_LOCKOUT_SEC: float = 900.0  # Never retry within 15 minutes of a loss
    CORPSE_TIMER_BUDGET_SEC: float = 900.0
    KEEP_LADDER_DEFAULTS: dict[str, int] = {
        "orc thief": 3,
        "gorstal": 7,
        "yigos": 9,
    }

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        survival: SurvivalPlanner,
        skills: Optional[Any] = None,
        clock: Optional[Callable[[], float]] = None,
        blood: Optional[Any] = None,
        supplies: Optional[Any] = None,
        ankheg_min_level: int = 25,
        ankheg_farm_min_level: int = 30,
        ankheg_farm_window_min: int = 14,
        ankheg_farm_window_max: int = 22,
        ankheg_farm_min_heals: int = 5,
        run_analyzer: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.survival = survival
        self.skills = skills
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self.blood = blood
        self.supplies = supplies
        self.ankheg_min_level = int(ankheg_min_level)
        self.ankheg_farm_min_level = int(ankheg_farm_min_level)
        self.ankheg_farm_window_min = int(ankheg_farm_window_min)
        self.ankheg_farm_window_max = int(ankheg_farm_window_max)
        self.ankheg_farm_min_heals = int(ankheg_farm_min_heals)
        self.run_analyzer = run_analyzer
        self.knowledge = knowledge
        self.world_intel = world_intel

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._monotonic_clock is None or self._monotonic_clock is time.monotonic:
            return float(time.time())
        val = float(self._clock())
        if val >= _UTC_EPOCH_FLOOR:
            return val
        return _FAKE_UTC_OFFSET + val

    # ------------------------------------------------------------------
    # 1. Danger Model & Special Attack Detection
    # ------------------------------------------------------------------
    @staticmethod
    def score_consider_parts(consider_text: Optional[str]) -> tuple[Optional[int], bool, bool]:
        """Score DoD two-part Consider text (Experience + Strength/Constitution).

        Returns (total_score_or_None, exp_matched, str_matched).
        """
        if not consider_text:
            return None, False, False
        low = strip_ansi(consider_text).lower()

        exp_rules: tuple[tuple[str, int], ...] = (
            ("you are far more experienced", -3),
            ("extremely inexperienced", -3),
            ("very inexperienced", -3),
            ("far less experienced", -3),
            ("much less experienced", -3),
            ("is not nearly as experienced", -3),
            ("naked and weaponless", -3),
            ("no match for you", -3),
            ("slightly less experienced", -1),
            ("somewhat less experienced", -1),
            ("you are more experienced", -2),
            ("not nearly as experienced as you", -2),
            ("less experienced", -2),
            ("easy kill", -2),
            ("you are not nearly as experienced", 2),
            ("about as experienced", 0),
            ("just about as experienced", 0),
            ("equally experienced", 0),
            ("same experience", 0),
            ("as experienced as you", 0),
            ("perfect match", 0),
            ("extremely experienced", 5),
            ("incredibly", 5),
            ("vastly", 5),
            ("great teacher", 5),
            ("godlike", 5),
            ("death will thank", 5),
            ("far more experienced", 3),
            ("much more experienced", 3),
            ("you are no match", 3),
            ("slightly more experienced", 1),
            ("somewhat more experienced", 1),
            ("more experienced", 2),
        )
        str_rules: tuple[tuple[str, int], ...] = (
            ("lot of luck and equipment", 4),
            ("built like a fortress", 4),
            ("towering", 4),
            ("like a mountain", 4),
            ("immortal", 4),
            ("towers over", 3),
            ("crush you", 3),
            ("extremely strong", 3),
            ("vastly stronger", 3),
            ("with a needle", -3),
            ("like an ant", -3),
            ("pathetic", -3),
            ("far weaker", -3),
            ("much weaker", -3),
            ("feeble", -3),
            ("puny", -3),
            ("twig", -3),
            ("frail", -3),
            ("feather", -3),
            ("slightly weaker", -1),
            ("somewhat weaker", -1),
            ("weaker", -2),
            ("weak", -2),
            ("evenly matched", 0),
            ("fair fight", 0),
            ("about as strong", 0),
            ("bit of luck", 2),
            ("far stronger", 2),
            ("much stronger", 2),
            ("much tougher", 2),
            ("lot tougher", 2),
            ("slightly stronger", 1),
            ("somewhat stronger", 1),
            ("bit tough", 1),
            ("stronger", 2),
            ("tougher", 1),
        )

        exp_score = 0
        exp_matched = False
        for phrase, pts in exp_rules:
            if phrase in low:
                exp_score = pts
                exp_matched = True
                break

        str_score = 0
        str_matched = False
        for phrase, pts in str_rules:
            if phrase in low:
                str_score = pts
                str_matched = True
                break

        if not exp_matched and not str_matched:
            return None, False, False
        return exp_score + str_score, exp_matched, str_matched

    @staticmethod
    def _tier_from_score(total: int) -> tuple[str, float, bool]:
        if total >= 2:
            return "far_stronger", 3.5, True
        if total == 1:
            return "tough", 1.8, False
        if total == 0:
            return "even", 1.0, False
        if total in (-1, -2):
            return "easy", 0.5, False
        return "trivial", 0.2, False

    @staticmethod
    def evaluate_consider(consider_text: Optional[str]) -> tuple[str, float, bool, Optional[int]]:
        if not consider_text:
            return "unknown", 1.0, False, None
        low = strip_ansi(consider_text).lower()
        mob_lvl: Optional[int] = None
        m_lvl = re.search(r"\blevel\s+(\d+)\b", low)
        if m_lvl:
            mob_lvl = int(m_lvl.group(1))

        # 1. Deadliest explicit tiers take highest precedence
        tier_name, weight, far_stronger, phrases = CONSIDER_TIERS[-1]
        if any(p in low for p in phrases):
            return tier_name, weight, far_stronger, mob_lvl

        # 2. If both Experience & Strength parts appear, score them together (CartoBot two-part rule)
        total_score, exp_hit, str_hit = BossEngine.score_consider_parts(low)
        if exp_hit and str_hit and total_score is not None:
            t_name, t_wt, t_far = BossEngine._tier_from_score(total_score)
            return t_name, t_wt, t_far, mob_lvl

        # 3. Single-phrase DoD/test consider tiers
        for tier_name, weight, far_stronger, phrases in reversed(CONSIDER_TIERS[:-1]):
            if any(p in low for p in phrases):
                return tier_name, weight, far_stronger, mob_lvl

        # 4. Partial two-part score fallback (when only Experience or Strength matched)
        if total_score is not None:
            t_name, t_wt, t_far = BossEngine._tier_from_score(total_score)
            return t_name, t_wt, t_far, mob_lvl

        return "unknown", 1.0, False, mob_lvl

    @staticmethod
    def detect_special_attack_line(
        plain_line: str,
        *,
        mob_name: Optional[str] = None,
        mob_keyword: Optional[str] = None,
    ) -> Optional[str]:
        """Identify special attack / non-normal-damage mob combat messages."""
        clean = strip_ansi(plain_line).strip()
        if not clean:
            return None
        low = clean.lower()

        # Ignore common benign system/combat lines
        if (
            low.startswith("you ")
            or low.startswith("your ")
            or low.endswith("is dead!!")
            or "experience points" in low
            or low.startswith("[")
            or low.startswith("<")
        ):
            return None

        if any(h in low for h in SPECIAL_ATTACK_HINTS):
            return clean

        # If the mob's name/keyword appears in an unparsed combat line, treat as special attack
        if mob_name and mob_name.lower() in low:
            return clean
        if mob_keyword and len(mob_keyword) >= 3 and re.search(rf"\b{re.escape(mob_keyword.lower())}\b", low):
            return clean
        return None

    def _area_catalog_danger(self, area: Optional[str]) -> tuple[float, list[str]]:
        if not area:
            return 0.0, []
        reasons: list[str] = []
        bonus = 0.0
        for entry in self.db.get_quest_catalog():
            hay = " ".join(
                str(entry.get(k) or "")
                for k in ("title", "keyword", "story_text")
            ).lower()
            if area.lower() not in hay:
                continue
            mob_r = entry.get("mobiles_rating")
            ov_r = entry.get("overall_rating")
            mob_rank = self.db.get_rating_rank(mob_r) if mob_r else None
            ov_rank = self.db.get_rating_rank(ov_r) if ov_r else None
            if mob_rank is not None:
                bonus = max(bonus, mob_rank * 0.4)
                reasons.append(f"area_mobiles:{mob_r}({mob_rank})")
            if ov_rank is not None:
                bonus = max(bonus, ov_rank * 0.35)
                reasons.append(f"area_overall:{ov_r}({ov_rank})")
        return bonus, reasons

    @staticmethod
    def _effective_hp_scale(state: dict[str, Any]) -> Optional[int]:
        raw_max = state.get("hp_max")
        if raw_max is not None and int(raw_max) > 0:
            return int(raw_max)
        raw_cur = state.get("hp_cur")
        if raw_cur is not None and int(raw_cur) > 0:
            return int(raw_cur)
        return None

    def compute_weak_gear_handicap(
        self,
        state: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Detect weak hitroll (<5) or under-leveled weapon (<60% expected average damage)."""
        st = state if state is not None else self.db.get_character_state()
        char_lvl = max(1, int(st.get("level") or 1))
        raw_hr = st.get("hitroll")
        hitroll: Optional[int] = int(raw_hr) if raw_hr is not None else None
        weapon_ratio = 1.0
        reasons: list[str] = []

        if hitroll is not None and hitroll < 5:
            reasons.append(f"low_hitroll:{hitroll}<5")

        equipped = self.db.get_equipped_gear() if hasattr(self.db, "get_equipped_gear") else []
        for g in equipped:
            slot_low = str(g.get("slot") or "").lower()
            if slot_low not in ("wield", "wielded", "main_hand", "weapon"):
                continue
            avg_dmg = g.get("avg_damage")
            if avg_dmg is None:
                mn_d = g.get("min_damage")
                mx_d = g.get("max_damage")
                if mn_d is not None and mx_d is not None and float(mx_d) > 0:
                    avg_dmg = (float(mn_d) + float(mx_d)) / 2.0
            if avg_dmg is not None and float(avg_dmg) > 0:
                expected_avg = max(3.0, char_lvl * 0.65)
                weapon_ratio = round(float(avg_dmg) / expected_avg, 3)
                if weapon_ratio < 0.60:
                    reasons.append(f"weak_weapon_ratio:{weapon_ratio:.2f}<0.60")
            break

        weak = bool((hitroll is not None and hitroll < 5) or weapon_ratio < 0.60)
        return {
            "hitroll": hitroll,
            "weapon_ratio": weapon_ratio,
            "handicap": 2 if weak else 0,
            "weak_gear": weak,
            "reasons": reasons,
        }

    @staticmethod
    def _cartobot_consider_base_level(
        mob: dict[str, Any],
        player_level: int,
    ) -> Optional[int]:
        """Translate a live Consider rating into Cartobot's player-level-relative kill threshold."""
        consider_text = str(mob.get("consider_text") or "")
        _, _, _, parsed_level = BossEngine.evaluate_consider(consider_text)

        # An explicit mob level is stronger evidence than a relative Consider phrase.
        explicit_level = mob.get("mob_level") or parsed_level
        if explicit_level is not None:
            return max(1, int(explicit_level))

        considered_at = mob.get("considered_player_level")
        if considered_at is None or int(considered_at) != int(player_level) or not consider_text:
            fallback = mob.get("kill_level")
            return max(1, int(fallback)) if fallback is not None else None

        score, exp_hit, strength_hit = BossEngine.score_consider_parts(consider_text)
        if score is not None:
            # Cartobot treats an unrecognized half of the two-part rating as dangerous (+3),
            # rather than silently treating a partial reply as an easy encounter.
            rating = int(score) + (0 if exp_hit else 3) + (0 if strength_hit else 3)
        else:
            tier, _, far_stronger, _ = BossEngine.evaluate_consider(consider_text)
            tier_ratings = {
                "trivial": -3,
                "easy": -2,
                "even": 0,
                "tough": 1,
                "far_stronger": 2,
            }
            if tier not in tier_ratings:
                return None
            rating = tier_ratings[tier]
            if far_stronger:
                rating = max(2, rating)

        wins = max(0, int(mob.get("wins_count") or 0))
        # Cartobot adds one level of caution for a never-beaten mob that is not
        # explicitly rated weaker than the player.
        unproven_edge = 1 if wins == 0 and rating >= 0 else 0
        return max(1, int(considered_at) + rating - 1 + unproven_edge)

    def compute_effective_mob_kill_level(
        self,
        mob_name: str,
        *,
        player_state: Optional[dict[str, Any]] = None,
    ) -> Optional[int]:
        """Combine Cartobot-relative Consider, persistent fight outcomes and weak-gear handicap."""
        st = player_state if player_state is not None else self.db.get_character_state()
        mob_clean = mob_name.strip()
        mob_bare = re.sub(r"^(?:a|an|the)\s+", "", mob_clean, flags=re.IGNORECASE).strip()
        mob_candidates = (
            mob_clean,
            mob_bare,
            f"a {mob_bare}",
            f"an {mob_bare}",
            f"the {mob_bare}",
        )
        mob_row = self.db.conn.execute(
            """
            SELECT * FROM mobs
            WHERE LOWER(name) IN (LOWER(?), LOWER(?), LOWER(?), LOWER(?), LOWER(?))
            ORDER BY CASE WHEN LOWER(name) = LOWER(?) THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (*mob_candidates, mob_clean),
        ).fetchone()
        mob_dict = dict(mob_row) if mob_row else {}
        player_level = max(1, int(st.get("level") or 1))
        base_lvl = self._cartobot_consider_base_level(mob_dict, player_level)
        if base_lvl is None:
            return None

        weak_info = self.compute_weak_gear_handicap(st)
        return compute_historical_kill_level(
            int(base_lvl),
            wins=int(mob_dict.get("wins_count") or 0),
            flees=int(mob_dict.get("flees_count") or 0),
            deaths=int(mob_dict.get("deaths_count") or 0),
            hitroll=weak_info["hitroll"],
            weapon_ratio=float(weak_info["weapon_ratio"]),
        )

    def compute_mob_danger(
        self,
        mob_name: str,
        *,
        area: Optional[str] = None,
        room_key: Optional[str] = None,
    ) -> MobDangerAssessment:
        st = self.db.get_character_state()
        char_lvl = int(st.get("level") or 1)
        hp_scale = self._effective_hp_scale(st)
        cur_gear_score = self.db.get_gear_metrics().get("gear_score")
        weak_info = self.compute_weak_gear_handicap(st)
        weak_handicap = int(weak_info["handicap"])

        mob_clean = mob_name.strip()
        mob_bare = re.sub(r"^(?:a|an|the)\s+", "", mob_clean, flags=re.IGNORECASE).strip()
        mob_row = self.db.conn.execute(
            """
            SELECT * FROM mobs
            WHERE LOWER(name) IN (LOWER(?), LOWER(?))
            ORDER BY CASE WHEN LOWER(name) = LOWER(?) THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (mob_clean, mob_bare, mob_clean),
        ).fetchone()
        mob_dict = dict(mob_row) if mob_row else {}
        consider_text = mob_dict.get("consider_text")
        mob_level = mob_dict.get("mob_level")

        tier, consider_weight, far_stronger, parsed_lvl = self.evaluate_consider(consider_text)
        if mob_level is None and parsed_lvl is not None:
            mob_level = parsed_lvl

        reasons: list[str] = []
        if consider_text:
            reasons.append(f"consider={tier}")

        archive_prior: Optional[dict[str, Any]] = None
        try:
            from dod_bot_pkg.knowledge_access import get_repository_mob_prior

            archive_prior = get_repository_mob_prior(self.db, mob_name)
        except Exception:
            archive_prior = None

        archive_loss_risk = 0.0
        archive_level = archive_prior.get("kill_level") if archive_prior else None
        if archive_prior:
            arch_deaths = int(archive_prior.get("deaths") or 0)
            arch_flees = int(archive_prior.get("flees") or 0)
            if mob_level is None and archive_level is not None:
                mob_level = int(archive_level)
            if archive_level is not None:
                reasons.append(f"cartobot_historical_level={int(archive_level)}")
            if arch_deaths > 0:
                reasons.append(f"cartobot_historical_deaths={arch_deaths}")
            if arch_flees > 0:
                reasons.append(f"cartobot_historical_flees={arch_flees}")
            if arch_deaths > 0 or arch_flees > 0:
                archive_loss_risk = min(2.0, arch_deaths * 0.6 + arch_flees * 0.3)

        base_kill_lvl = self._cartobot_consider_base_level(mob_dict, char_lvl)
        if base_kill_lvl is None:
            base_kill_lvl = archive_level
        mob_wins = int(mob_dict.get("wins_count") or 0)
        mob_flees = int(mob_dict.get("flees_count") or 0)
        mob_deaths = int(mob_dict.get("deaths_count") or 0)

        level_diff = (int(mob_level) - char_lvl) if mob_level is not None else 0
        if level_diff >= 5:
            reasons.append(f"level_gap=+{level_diff}")
        if level_diff >= 8:
            far_stronger = True

        # Phase 2A: Stratified comparable encounter profile takes precedence when present
        profile = self.db.get_mob_combat_profile(
            mob_name,
            player_level=char_lvl,
            gear_score=cur_gear_score,
            now_utc=self._now_utc(),
        )
        has_encounters = bool(profile.get("has_encounter_records"))
        comp = profile["comparable"]
        life = profile["lifetime"]

        fights = self.db.get_boss_fights(mob_name, limit=25)
        for bf in fights:
            if bf.get("mob_level") and mob_level is None:
                mob_level = int(bf["mob_level"])

        special_attacks: list[str] = []
        max_burst = 0
        avg_dpr = 0.0
        deaths = 0
        flees = 0
        victories = 0
        lifetime_deaths = int(life.get("deaths") or 0)
        lifetime_flees = int(life.get("flees") or 0)
        lifetime_victories = int(life.get("victories") or 0)
        excluded_stale = int(comp.get("excluded_stale_count") or 0)
        confidence = float(comp.get("confidence") or 0.0)
        smoothed_loss_rate = float(comp.get("smoothed_loss_rate") or 0.0)
        smoothed_death_rate = float(comp.get("smoothed_death_rate") or 0.0)
        clean_burst_sample_count = int(comp.get("clean_burst_sample_count") or 0)
        confounded_burst_sample_count = int(comp.get("confounded_burst_sample_count") or 0)
        clean_rounds_count = int(comp.get("clean_rounds_total") or 0)
        confounded_rounds_count = int(comp.get("confounded_rounds_total") or 0)
        burst_measurement_confidence = str(comp.get("burst_measurement_confidence") or "unmeasured")

        if has_encounters:
            deaths = int(comp.get("deaths") or 0)
            flees = int(comp.get("flees") or 0)
            victories = int(comp.get("victories") or 0)
            max_burst = int(comp.get("robust_burst") or 0)
            avg_dpr = float(comp.get("avg_dpr") or 0.0)
            special_attacks = list(comp.get("special_attacks") or [])
            rw_deaths = float(comp.get("recency_weighted_deaths") or 0.0)
            rw_flees = float(comp.get("recency_weighted_flees") or 0.0)
            loss_score = rw_deaths * 3.0 + rw_flees * 1.5
            if int(comp.get("decisive_count") or 0) > 0:
                loss_score += smoothed_loss_rate * (1.2 + 2.5 * confidence)
                reasons.append(f"smoothed_loss={smoothed_loss_rate:.0%}")
            if excluded_stale > 0:
                reasons.append(f"excluded_stale={excluded_stale}")
            if confounded_burst_sample_count > 0 and clean_burst_sample_count == 0:
                reasons.append(f"confounded_burst_excluded={confounded_burst_sample_count}")
            loss_hard = bool(
                rw_deaths >= 0.45 or (rw_flees >= 0.45 and smoothed_loss_rate >= 0.25)
            )
        else:
            # Legacy fallback for callers/tests that only seeded boss_fights, mob_danger_stats, or combat_logs
            dstats = self.db.get_mob_danger_stats(mob_name)
            clog_rows = self.db.conn.execute(
                "SELECT damage_taken, rounds, result FROM combat_logs WHERE LOWER(mob_name) = LOWER(?) ORDER BY id DESC LIMIT 20",
                (mob_name.strip(),),
            ).fetchall()

            max_burst = int(dstats["max_burst"]) if dstats else 0
            avg_dpr = float(dstats["avg_dpr"]) if dstats else 0.0
            if dstats:
                try:
                    special_attacks.extend(json.loads(dstats.get("special_attacks_json") or "[]"))
                except json.JSONDecodeError:
                    pass
                if not fights and not clog_rows:
                    deaths = int(dstats.get("deaths") or 0)
                    flees = int(dstats.get("flees") or 0)
                    victories = int(dstats.get("victories") or 0)

            for bf in fights:
                comp_w, stale = encounter_comparability_weight(
                    bf.get("player_level"),
                    bf.get("gear_score"),
                    char_lvl,
                    cur_gear_score,
                )
                if stale or comp_w <= 0.0:
                    excluded_stale += 1
                    continue
                max_burst = max(max_burst, int(bf.get("max_burst") or 0))
                if float(bf.get("avg_dpr") or 0.0) > avg_dpr:
                    avg_dpr = float(bf["avg_dpr"])
                try:
                    for sp in json.loads(bf.get("special_attacks_json") or "[]"):
                        if sp not in special_attacks:
                            special_attacks.append(sp)
                except json.JSONDecodeError:
                    pass
                out = str(bf.get("outcome") or "").lower()
                if out == "death":
                    deaths += 1
                elif out in ("fled", "flee", "loss"):
                    flees += 1
                elif out == "victory":
                    victories += 1

            for cl in clog_rows:
                rds = max(1, int(cl["rounds"] or 1))
                dmg = int(cl["damage_taken"] or 0)
                est_dpr = dmg / rds
                if avg_dpr == 0.0 and est_dpr > 0:
                    avg_dpr = est_dpr
                res_str = str(cl["result"] or "").lower()
                if res_str == "death" and not fights:
                    deaths += 1
                elif res_str in ("fled", "flee") and not fights:
                    flees += 1
                elif res_str == "victory" and not fights:
                    victories += 1

            lifetime_deaths = deaths
            lifetime_flees = flees
            lifetime_victories = victories
            decisive_n = deaths + flees + victories
            confidence = round(decisive_n / (decisive_n + 4.0), 4) if decisive_n > 0 else 0.0
            smoothed_loss_rate = round((deaths + flees + 0.5) / (decisive_n + 2.0), 4) if decisive_n > 0 else 0.0
            smoothed_death_rate = round((deaths + 0.25) / (decisive_n + 2.0), 4) if decisive_n > 0 else 0.0
            loss_score = deaths * 3.0 + flees * 1.5
            loss_hard = bool(deaths > 0 or flees > 0)
            if max_burst > 0:
                burst_measurement_confidence = "legacy"

        # Area quest_catalog rating contribution
        area_name = area or st.get("room_area")
        area_bonus, area_reasons = self._area_catalog_danger(area_name)
        reasons.extend(area_reasons)

        if max_burst > 0:
            reasons.append(f"max_burst={max_burst}")
        if special_attacks:
            reasons.append(f"specials={len(special_attacks)}")
        if deaths > 0 or flees > 0:
            reasons.append(f"losses(deaths={deaths},flees={flees})")

        expected_burst = max_burst
        if expected_burst <= 0 and avg_dpr > 0:
            expected_burst = int(round(avg_dpr * 1.5))
        if expected_burst <= 0 and (far_stronger or level_diff >= 5):
            if hp_scale is not None:
                expected_burst = max(1, int(round(hp_scale * 0.25)))
            else:
                expected_burst = 15

        eff_wins = max(victories, mob_wins)
        eff_flees = max(flees, mob_flees)
        eff_deaths = max(deaths, mob_deaths)
        hist_kill_lvl = compute_historical_kill_level(
            int(base_kill_lvl) if base_kill_lvl is not None else None,
            wins=eff_wins,
            flees=eff_flees,
            deaths=eff_deaths,
            hitroll=weak_info["hitroll"],
            weapon_ratio=float(weak_info["weapon_ratio"]),
        )
        if weak_handicap > 0:
            reasons.append(f"weak_gear_handicap=+{weak_handicap}")
        if hist_kill_lvl is not None:
            reasons.append(f"kill_level={hist_kill_lvl}")
            if hist_kill_lvl >= char_lvl + 8:
                far_stronger = True

        burst_ratio = (max_burst / float(hp_scale)) * 8.0 if hp_scale else (8.0 if max_burst >= 15 else 0.0)
        danger_score = (
            consider_weight * 2.0
            + max(0, level_diff) * 0.45
            + (weak_handicap * 0.5)
            + area_bonus
            + burst_ratio
            + len(special_attacks) * 1.2
            + loss_score
            + archive_loss_risk
        )
        if hp_scale:
            burst_frac = 0.35 if (hp_scale < 100 and deaths == 0 and flees == 0 and not special_attacks) else 0.20
            burst_hard = max_burst >= max(1, int(hp_scale * burst_frac))
            if max_burst > 0 and float(hp_scale) < HIT_MARGIN * float(max_burst):
                reasons.append(f"hit_margin_exceeded:{hp_scale}<{HIT_MARGIN}x{max_burst}")
                burst_hard = True
        else:
            burst_hard = max_burst >= 15
        is_boss_or_hard = bool(
            far_stronger
            or loss_hard
            or len(special_attacks) > 0
            or burst_hard
            or danger_score >= 4.5
            or (mob_level is not None and mob_level >= char_lvl + 5)
            or (hist_kill_lvl is not None and hist_kill_lvl >= char_lvl + 5)
        )

        assessment = MobDangerAssessment(
            mob_name=mob_name,
            danger_score=round(danger_score, 3),
            tier=tier,
            far_stronger=far_stronger,
            is_boss_or_hard=is_boss_or_hard,
            expected_burst=expected_burst,
            avg_dpr=round(avg_dpr, 2),
            mob_level=mob_level,
            consider_text=consider_text,
            special_attacks=special_attacks,
            deaths=deaths,
            flees=flees,
            reasons=reasons,
            victories=victories,
            confidence=confidence,
            smoothed_loss_rate=smoothed_loss_rate,
            smoothed_death_rate=smoothed_death_rate,
            lifetime_deaths=lifetime_deaths,
            lifetime_flees=lifetime_flees,
            lifetime_victories=lifetime_victories,
            excluded_stale_encounters=excluded_stale,
            clean_burst_sample_count=clean_burst_sample_count,
            confounded_burst_sample_count=confounded_burst_sample_count,
            clean_rounds_count=clean_rounds_count,
            confounded_rounds_count=confounded_rounds_count,
            burst_measurement_confidence=burst_measurement_confidence,
            historical_kill_level=hist_kill_lvl,
            weak_gear_handicap=weak_handicap,
        )
        if not is_non_mob_entity(mob_name):
            self.db.upsert_mob_danger_stats(
                mob_name=mob_name,
                danger_score=assessment.danger_score,
                max_burst=max_burst,
                avg_dpr=avg_dpr,
                special_attacks=special_attacks,
                deaths=deaths,
                flees=flees,
                victories=victories,
                is_boss=is_boss_or_hard,
                notes=", ".join(reasons[:6]) if reasons else None,
                replace_counts=has_encounters,
            )
        return assessment

    # ------------------------------------------------------------------
    # 2. Dynamic Flee Threshold & Heal-vs-Flee Decision
    # ------------------------------------------------------------------
    @staticmethod
    def compute_dynamic_flee_hp_pct(
        max_burst: int, max_hp: Optional[int]
    ) -> float:
        """flee_hp = min(0.80, max(0.35, 2.0 * max_burst / max_hp))."""
        if not max_hp or int(max_hp) <= 0 or int(max_burst) <= 0:
            return 0.35
        ratio = (2.0 * float(max_burst)) / float(max_hp)
        return round(min(0.80, max(0.35, ratio)), 4)

    def _resolve_tactical_thresholds(
        self,
        *,
        mob_name: Optional[str] = None,
        area: Optional[str] = None,
    ) -> dict[str, Any]:
        if self.run_analyzer is not None:
            return self.run_analyzer.get_tactical_thresholds(mob_name=mob_name, area=area)
        st = self.db.get_character_state()
        ad = self.db.get_merged_adaptive_params(
            mob_name=mob_name, area=area, class_name=st.get("class_name")
        )
        heal_hp_pct = float(ad.get("heal_hp_pct") or 0.55)
        flee_hp_pct = float(ad.get("flee_hp_pct") or 0.35)
        ad_extra = ad.get("extra") or {}
        pre_buff_required = bool(ad_extra.get("pre_buff_required", False))
        require_full_hp_before_pull = False
        matched_scopes: list[str] = list(ad.get("matched_scopes") or [])
        keys = ["global"]
        if area and str(area).strip():
            keys.append(f"area:{str(area).strip()}")
        if mob_name and str(mob_name).strip():
            keys.append(f"mob:{str(mob_name).strip()}")
        for sk in keys:
            ov = self.db.get_tactical_override(sk)
            if not ov:
                continue
            if str(ov["scope_key"]) not in matched_scopes:
                matched_scopes.append(str(ov["scope_key"]))
            if ov.get("heal_hp_pct") is not None:
                heal_hp_pct = max(heal_hp_pct, float(ov["heal_hp_pct"]))
            if ov.get("flee_hp_pct") is not None:
                flee_hp_pct = max(flee_hp_pct, float(ov["flee_hp_pct"]))
            if ov.get("pre_buff_required"):
                pre_buff_required = True
            if ov.get("require_full_hp_before_pull"):
                require_full_hp_before_pull = True
        return {
            "heal_hp_pct": round(heal_hp_pct, 4),
            "flee_hp_pct": round(flee_hp_pct, 4),
            "rest_hp_mult": float(ad.get("rest_hp_mult") or 1.4),
            "preferred_style": ad.get("preferred_style"),
            "pre_buff_required": pre_buff_required,
            "require_full_hp_before_pull": require_full_hp_before_pull,
            "matched_scopes": matched_scopes,
        }

    def _find_available_heal_option(self) -> Optional[dict[str, Any]]:
        """Check class healing spells/skills (respecting bp safety buffer) then identified healing consumables."""
        st = self.db.get_character_state()
        cls = st.get("class_name")
        res_cur = st.get("resource_cur")
        uses_bp = self.survival.uses_blood_points()

        # Check character's unlocked AND practised (>0%) heal spells/skills first
        if cls:
            char_name = st.get("char_name") or "Player"
            eff_lvl = int(st.get("level") or 100)
            skills = self.db.get_unlocked_skills(cls, eff_lvl)
            # Prefer strongest heal first
            preferred_order = ("restoration", "heal", "cure critical", "cure serious", "cure light", "regenerate", "refresh")
            skill_names = {
                s["name"].strip().lower(): s
                for s in skills
                if self.db.character_has_usable_skill(
                    cls, s["name"], eff_lvl, char_name=char_name
                )
            }
            for hname in preferred_order:
                if hname in skill_names:
                    if (
                        self.gate.is_on_cooldown(f"combat:heal:{hname}")
                        or self.gate.is_on_cooldown(f"combat:noflee_heal:{hname}")
                        or self.gate.is_on_cooldown(f"combat:safe_heal:{hname}")
                    ):
                        continue
                    cost = 15 if skill_names[hname]["type"].lower() == "spell" else 0
                    if self.skills is not None and hasattr(self.skills, "_estimate_skill_cost"):
                        cost = self.skills._estimate_skill_cost(hname, skill_names[hname]["type"])
                    if uses_bp and cost > 0:
                        ok_bp, _ = self.survival.can_spend_bp(cost)
                        if not ok_bp:
                            continue
                    elif res_cur is not None and cost > 0 and int(res_cur) < cost:
                        continue
                    cmd = f"cast '{hname}'" if skill_names[hname]["type"].lower() == "spell" else hname
                    return {"kind": "spell", "name": hname, "command": cmd, "cost": cost}

        # Fallback: identified healing consumables with count > 0
        if self.supplies is not None:
            hp_cur_val = int(st.get("hp_cur") or 0)
            c_heal = self.supplies.select_combat_heal_consumable(
                hp_cur=hp_cur_val,
                expected_burst=0,
            )
            if c_heal is not None:
                return c_heal
            return None

        heals = self.db.get_consumables(role="healing", identified_only=True)
        if heals:
            char_name = (st.get("char_name") or "Player").strip()
            stomach_blk = False
            if self.survival is not None and hasattr(self.survival, "is_stomach_potion_blocked"):
                stomach_blk, _ = self.survival.is_stomach_potion_blocked()
            for top in heals:
                itype = str(top.get("item_type") or "").lower()
                if stomach_blk and itype == "potion":
                    continue
                if itype == "scroll":
                    sreq = self.db.get_scroll_requirement(top["item_key"], char_name)
                    if sreq and sreq.get("result") == "too_complex":
                        continue
                verb = "quaff" if itype == "potion" else "recite"
                return {
                    "kind": "consumable",
                    "name": top["item_name"],
                    "item_key": top["item_key"],
                    "item_type": itype,
                    "command": f"{verb} {top['keyword']}",
                }
        return None

    def decide_survival_action(
        self,
        *,
        mob_name: Optional[str] = None,
        fight_max_burst: int = 0,
        enemy_count: int = 1,
        outnumbered_threshold: int = 2,
        allow_flee: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Decide 'fight', 'heal', or 'flee' using dynamic burst-scaled flee_hp.

        Never returns 'flee' when in Yigos's room / danger-adjacent with random flee,
        or when `allow_flee=False` (e.g. Ankheg room where fleeing triggers entry aggro).
        """
        st = self.db.get_character_state()
        hp_cur = int(st.get("hp_cur") or 0)
        raw_hp_max = st.get("hp_max")
        hp_max = int(raw_hp_max) if (raw_hp_max is not None and int(raw_hp_max) > 0) else None
        if hp_max is not None:
            hp_pct = max(0.0, float(hp_cur) / float(hp_max))
        else:
            hp_pct = 1.0 if hp_cur > 0 else 0.0
        cur_room = st.get("room_key")

        # Determine if random flee is forbidden in current/adjacent danger context
        flee_allowed = True if allow_flee is None else bool(allow_flee)
        if allow_flee is None and cur_room:
            if self.db.is_yigos_room(cur_room) or self.db.is_room_adjacent_to_danger(cur_room) is not None:
                flee_help = (self.db.get_help_topic_body("flee") or "").lower()
                if not flee_help or "random" in flee_help:
                    flee_allowed = False

        hist_burst = 0
        if mob_name:
            prof = self.db.get_mob_combat_profile(
                mob_name,
                player_level=st.get("level"),
                gear_score=self.db.get_gear_metrics().get("gear_score"),
                now_utc=self._now_utc(),
            )
            if prof.get("has_encounter_records"):
                hist_burst = int(prof["comparable"].get("robust_burst") or 0)
            else:
                ds = self.db.get_mob_danger_stats(mob_name)
                if ds:
                    hist_burst = int(ds.get("max_burst") or 0)
        effective_burst = max(int(fight_max_burst), hist_burst)
        thresholds = self._resolve_tactical_thresholds(
            mob_name=mob_name,
            area=st.get("room_area"),
        )
        heal_hp_pct = max(0.55, float(thresholds.get("heal_hp_pct") or 0.55))
        flee_hp = round(
            max(
                self.compute_dynamic_flee_hp_pct(effective_burst, hp_max),
                float(thresholds.get("flee_hp_pct") or 0.35),
            ),
            4,
        )

        if enemy_count >= outnumbered_threshold:
            if flee_allowed:
                return {"action": "flee", "flee_hp_pct": flee_hp, "heal_hp_pct": heal_hp_pct, "reason": f"outnumbered:{enemy_count}"}

        if self.survival.uses_blood_points() and self.survival.is_bp_critical():
            if flee_allowed:
                return {"action": "flee", "flee_hp_pct": flee_hp, "heal_hp_pct": heal_hp_pct, "reason": "critical_bp_buffer"}

        burst_allows = effective_burst <= 0 or hp_cur > effective_burst

        if hp_pct >= flee_hp:
            if hp_pct < heal_hp_pct and (burst_allows or not flee_allowed):
                heal_opt = self._find_available_heal_option()
                if heal_opt is not None:
                    return {
                        "action": "heal",
                        "flee_hp_pct": flee_hp,
                        "heal_hp_pct": heal_hp_pct,
                        "hp_pct": hp_pct,
                        "effective_burst": effective_burst,
                        "heal_option": heal_opt,
                        "reason": f"early_heal:hp={hp_cur}<{heal_hp_pct:.0%}",
                    }
            return {
                "action": "fight",
                "flee_hp_pct": flee_hp,
                "heal_hp_pct": heal_hp_pct,
                "hp_pct": hp_pct,
                "effective_burst": effective_burst,
                "reason": "hp_safe",
            }

        # Below dynamic/tuned flee threshold: heal first if heal available and (burst allows or flee is forbidden)
        heal_opt = self._find_available_heal_option()
        if heal_opt is not None and (burst_allows or not flee_allowed):
            return {
                "action": "heal",
                "flee_hp_pct": flee_hp,
                "heal_hp_pct": heal_hp_pct,
                "hp_pct": hp_pct,
                "effective_burst": effective_burst,
                "heal_option": heal_opt,
                "reason": f"heal_before_flee:hp={hp_cur},burst={effective_burst}",
            }

        if not flee_allowed:
            return {
                "action": "fight",
                "flee_hp_pct": flee_hp,
                "heal_hp_pct": heal_hp_pct,
                "hp_pct": hp_pct,
                "effective_burst": effective_burst,
                "reason": "flee_forbidden_fight_or_recall",
            }

        return {
            "action": "flee",
            "flee_hp_pct": flee_hp,
            "heal_hp_pct": heal_hp_pct,
            "hp_pct": hp_pct,
            "effective_burst": effective_burst,
            "reason": f"low_hp:{hp_pct:.2%}<{flee_hp:.0%}(burst={effective_burst})",
        }

    # ------------------------------------------------------------------
    # 3. Retry Lockout (Never < 15m of Loss) & Readiness Gate
    # ------------------------------------------------------------------
    def _current_gear_score(self) -> float:
        rows = self.db.conn.execute("SELECT score FROM equipped_gear").fetchall()
        return round(sum(float(r["score"] or 0.0) for r in rows), 2)

    def can_retry_boss(
        self, mob_name: str, *, cooldown_hours: float = 4.0
    ) -> tuple[bool, str]:
        loss = self.db.get_latest_loss_for_mob(mob_name)
        if not loss:
            return True, "no_prior_loss"

        now_utc = self._now_utc()
        st = self.db.get_character_state()
        cur_lvl = int(st.get("level") or 0)
        cur_hp_max = int(st.get("hp_max") or 0)
        cur_gear = self._current_gear_score()

        old_lvl = int(loss.get("player_level") or 0)
        old_hp_max = int(loss.get("player_max_hp") or 0)
        old_gear = float(loss.get("gear_score") or 0.0)
        readiness_improved = (
            cur_lvl > old_lvl or cur_hp_max > old_hp_max or cur_gear > old_gear
        )

        loss_utc = _valid_utc_epoch(loss.get("clock_ts"))
        if loss_utc is None or loss_utc > now_utc + 300.0:
            iso_utc = _parse_utc_iso(loss.get("ts"))
            if iso_utc is not None and _UTC_EPOCH_FLOOR <= iso_utc <= now_utc + 300.0:
                loss_utc = iso_utc
            else:
                if readiness_improved:
                    return True, "readiness_improved_after_ambiguous_loss_ts"
                return True, "legacy_unparseable_loss_ts_ignored"

        elapsed = max(0.0, now_utc - loss_utc)
        if elapsed < self.POST_LOSS_LOCKOUT_SEC:
            rem = int(self.POST_LOSS_LOCKOUT_SEC - elapsed)
            return False, f"post_loss_15m_lockout:{rem}s_remaining"

        if readiness_improved:
            return True, "readiness_improved_after_lockout"

        if elapsed >= float(cooldown_hours) * 3600.0:
            return True, f"cooldown_{cooldown_hours}h_elapsed"

        return False, "awaiting_readiness_improvement_or_cooldown"

    @staticmethod
    def _normalize_buff_name(raw: str) -> str:
        s = str(raw or "").strip().lower()
        m = re.match(r"^(?:cast|c)\s+['\"]?([^'\"]+?)['\"]?\s*$", s)
        if m:
            s = m.group(1).strip()
        return s

    @classmethod
    def _missing_required_buffs(
        cls, required_buffs: list[str], active_buffs: set[str]
    ) -> list[str]:
        if not required_buffs:
            return []
        norm_active = {cls._normalize_buff_name(b) for b in active_buffs if str(b).strip()}
        missing: list[str] = []
        for req in required_buffs:
            norm_req = cls._normalize_buff_name(req)
            if not norm_req:
                continue
            if norm_req not in norm_active and not any(
                norm_req in ab or ab in norm_req for ab in norm_active if ab
            ):
                missing.append(req)
        return missing

    def is_identify_capable(self) -> bool:
        st = self.db.get_character_state()
        cls = st.get("class_name")
        eff_lvl = int(st.get("level") or 1)
        if self.db.character_has_usable_skill(
            cls, "identify", eff_lvl, char_name=st.get("char_name")
        ):
            return True
        if bool(self.db.get_kv("book_of_the_lands_verified")):
            return True
        return False

    def has_sufficient_item_data(self, min_rows: int = 10) -> bool:
        return (self.db.get_item_stats_count() >= int(min_rows)) or self.is_identify_capable()

    def can_run_boss_readiness(self) -> tuple[bool, str]:
        if not self.has_sufficient_item_data():
            skips = self.db.get_kv("data_gate_skips", {})
            if not isinstance(skips, dict):
                skips = {}
            if skips.get("boss_readiness") != "skipped: no item data":
                logger.info("boss_readiness skipped: no item data")
                skips["boss_readiness"] = "skipped: no item data"
                self.db.set_kv("data_gate_skips", skips)
            return False, "skipped: no item data"
        return True, "ok"

    def check_readiness(
        self,
        mob_name: str,
        target_room_key: Optional[str] = None,
        *,
        cooldown_hours: float = 4.0,
        respect_data_gate: bool = False,
    ) -> dict[str, Any]:
        """Full pre-boss readiness check across HP, resources, buffs, heals, flee path, corpse run, and lockout."""
        st = self.db.get_character_state()
        room_key = target_room_key or st.get("room_key")
        if respect_data_gate:
            ok_data, gate_reason = self.can_run_boss_readiness()
            if not ok_data:
                return {
                    "ready": False,
                    "skipped": True,
                    "reason": gate_reason,
                    "mob_name": mob_name,
                    "room_key": room_key,
                    "failed_checks": [gate_reason],
                    "reasons": [gate_reason],
                    "recommended_goal": "levelling",
                }
        danger = self.compute_mob_danger(mob_name, area=st.get("room_area"), room_key=room_key)

        hp_cur = int(st.get("hp_cur") or 0)
        hp_max = self._effective_hp_scale(st)
        res_cur = int(st.get("resource_cur") or 0)
        res_max = int(st.get("resource_max") or 0)
        res_type = (st.get("resource_type") or "mana").lower()

        reasons: list[str] = []
        failed_checks: list[str] = []

        # 0. Retry lockout check
        retry_ok, retry_reason = self.can_retry_boss(mob_name, cooldown_hours=cooldown_hours)
        if not retry_ok:
            failed_checks.append("retry_lockout")
            reasons.append(retry_reason)

        char_lvl = int(st.get("level") or 1)
        yigos_strict = (
            "yigos" in mob_name.lower()
            and (
                char_lvl < self.ankheg_min_level
                or self.db.is_yigos_room(room_key)
                or self.db.is_room_adjacent_to_danger(room_key) is not None
            )
        )

        # 1. HP >= 3 * expected_burst (4 * for Yigos strict) AND max_hp >= HIT_MARGIN (2.5) * expected_burst
        if yigos_strict:
            min_hp_req = max(1, 4 * max(1, int(danger.expected_burst or 10)))
            hp_ok = hp_cur >= min_hp_req
            if not hp_ok:
                failed_checks.append("hp_below_4x_burst")
                reasons.append(f"hp_cur={hp_cur}<4*expected_burst({min_hp_req})")
        else:
            min_hp_req = max(1, 3 * int(danger.expected_burst))
            hp_ok = hp_cur >= min_hp_req
            if not hp_ok:
                failed_checks.append("hp_below_3x_burst")
                reasons.append(f"hp_cur={hp_cur}<3*expected_burst({min_hp_req})")
        if int(danger.expected_burst or 0) > 0 and hp_max is not None and float(hp_max) < HIT_MARGIN * float(danger.expected_burst):
            if "hp_below_3x_burst" not in failed_checks and "hp_below_4x_burst" not in failed_checks:
                failed_checks.append("hp_max_below_hit_margin")
            reasons.append(f"hp_max={hp_max}<{HIT_MARGIN}*expected_burst({int(math.ceil(HIT_MARGIN * danger.expected_burst))})")

        # 1b. Cartobot favor hysteresis gate on risky/boss fights
        if hasattr(self.survival, "evaluate_favor_hysteresis"):
            fav_chk = self.survival.evaluate_favor_hysteresis()
            if fav_chk.get("needs_favor_recovery"):
                failed_checks.append("favor_below_floor")
                reasons.append(f"favor={fav_chk.get('rank')}({fav_chk.get('favor')})<target:{fav_chk.get('target')}")

        # 2. Resource / bp buffer & target_bp boss gate (full resource required for Yigos)
        resource_ok = True
        if yigos_strict and res_max > 0 and res_cur < res_max:
            resource_ok = False
            failed_checks.append("resource_not_full")
            reasons.append(f"res_cur={res_cur}<full({res_max})")

        if self.survival.uses_blood_points():
            if self.blood is not None:
                if not self.blood.has_boss_bp():
                    st_bp = self.blood.get_bp_status()
                    resource_ok = False
                    failed_checks.append("bp_below_target")
                    reasons.append(
                        f"bp_cur={st_bp['bp_cur']}<target_bp({st_bp['target_bp']})"
                    )
            else:
                target_bp_fallback = int(res_max * 0.80) if res_max > 0 else (self.survival.bp_safety_buffer + 30)
                if res_cur < target_bp_fallback:
                    resource_ok = False
                    failed_checks.append("bp_below_target")
                    reasons.append(f"bp_cur={res_cur}<target_bp({target_bp_fallback})")
            # Require safety buffer + reasonable fight reserve (30 bp)
            ok_bp, bp_msg = self.survival.can_spend_bp(30)
            if not ok_bp:
                resource_ok = False
                if "bp_buffer" not in failed_checks:
                    failed_checks.append("bp_buffer")
                    reasons.append(bp_msg)
        elif res_max > 0 and res_type in ("m", "mana", "psi"):
            if res_cur < int(res_max * 0.35):
                resource_ok = False
                failed_checks.append("low_mana")
                reasons.append(f"res_cur={res_cur}<35%_of_{res_max}")

        # 3. Buffs applied (every required pre-combat buff must be active)
        buffs_ok = True
        active_buffs = set(str(b).lower() for b in (self.db.get_kv("active_buffs", []) or []))
        required_buffs: list[str] = []
        if self.skills is not None and hasattr(self.skills, "build_combat_rotation"):
            rot = self.skills.build_combat_rotation()
            required_buffs = list(getattr(rot, "pre_combat_buffs", []) or [])
        missing_buffs = self._missing_required_buffs(required_buffs, active_buffs)
        if missing_buffs:
            buffs_ok = False
            failed_checks.append("buffs_not_applied")
            reasons.append(f"missing_buffs:{','.join(missing_buffs[:3])}")

        # 4. Healing available (spell or identified heal consumable)
        heal_opt = self._find_available_heal_option()
        healing_ok = heal_opt is not None
        if not healing_ok:
            failed_checks.append("no_healing_available")
            reasons.append("no_heal_spell_or_identified_healing_consumable")

        # 5. Known flee path from room
        flee_path_ok = True
        exits: list[dict[str, Any]] = []
        if room_key:
            exits = self.db.get_room_exits(room_key)
            unblocked = [e for e in exits if e.get("verified") and not e.get("is_locked") and not e.get("blocked_reason")]
            if not unblocked:
                flee_path_ok = False
                failed_checks.append("no_verified_flee_path")
                reasons.append(f"no_verified_exit_from:{room_key}")

        # 6. Corpse-run cost known (~15 min limit)
        corpse_run_sec: Optional[float] = None
        corpse_run_ok = True
        recall_key = self.db.get_kv("recall_room_key")
        if recall_key and room_key and recall_key != room_key:
            cr_path = find_shortest_path(self.db, str(recall_key), room_key, avoid_dangerous=False)
            if cr_path is None:
                corpse_run_ok = False
                failed_checks.append("corpse_run_unknown")
                reasons.append("no_path_from_recall_for_15m_corpse_run")
            else:
                corpse_run_sec = len(cr_path) * 3.0
                if corpse_run_sec > self.CORPSE_TIMER_BUDGET_SEC * 0.8:
                    corpse_run_ok = False
                    failed_checks.append("corpse_run_too_far")
                    reasons.append(f"corpse_run_est={corpse_run_sec:.0f}s>720s")
        elif room_key and not exits:
            corpse_run_ok = False
            failed_checks.append("corpse_run_unknown")
            reasons.append("unmapped_room_for_corpse_run")

        if bool(self.db.get_kv("repair_severe")):
            failed_checks.append("repair_severe")
            reasons.append("worn_gear_severely_damaged_needs_repair")

        ready = len(failed_checks) == 0
        recommended_goal: Optional[str] = None
        if not ready:
            if "hp_below_3x_burst" in failed_checks or "hp_below_4x_burst" in failed_checks or danger.far_stronger:
                recommended_goal = "gear"
            else:
                recommended_goal = "levelling"
            warn_cache = getattr(self, "_readiness_warn_ts", None)
            if warn_cache is None:
                warn_cache = {}
                setattr(self, "_readiness_warn_ts", warn_cache)
            warn_key = (mob_name.lower(), tuple(reasons))
            now_w = self._clock() if hasattr(self, "_clock") else time.monotonic()
            if (now_w - float(warn_cache.get(warn_key, -999999.0))) >= 60.0:
                warn_cache[warn_key] = now_w
                logger.warning("Boss readiness FAILED for '%s': %s", mob_name, "; ".join(reasons))
            else:
                logger.debug("Boss readiness FAILED for '%s': %s", mob_name, "; ".join(reasons))
            self.db.set_kv(
                "boss_readiness_blocked",
                {
                    "mob_name": mob_name,
                    "room_key": room_key,
                    "reasons": reasons,
                    "failed_checks": failed_checks,
                    "recommended_goal": recommended_goal,
                    "ts": self._now_utc(),
                },
            )
        else:
            existing_blk = self.db.get_kv("boss_readiness_blocked")
            if isinstance(existing_blk, dict) and existing_blk.get("mob_name", "").lower() == mob_name.lower():
                self.db.set_kv("boss_readiness_blocked", None)

        return {
            "ready": ready,
            "mob_name": mob_name,
            "room_key": room_key,
            "expected_burst": danger.expected_burst,
            "min_hp_required": min_hp_req,
            "hp_ok": hp_ok,
            "resource_ok": resource_ok,
            "buffs_ok": buffs_ok,
            "healing_ok": healing_ok,
            "flee_path_ok": flee_path_ok,
            "corpse_run_ok": corpse_run_ok,
            "corpse_run_est_sec": corpse_run_sec,
            "retry_ok": retry_ok,
            "failed_checks": failed_checks,
            "reasons": reasons,
            "recommended_goal": recommended_goal,
            "danger": danger,
        }

    def evaluate_boss_readiness_gated(
        self,
        mob_name: str,
        target_room_key: Optional[str] = None,
        *,
        cooldown_hours: float = 4.0,
    ) -> dict[str, Any]:
        return self.check_readiness(
            mob_name,
            target_room_key=target_room_key,
            cooldown_hours=cooldown_hours,
            respect_data_gate=True,
        )

    # ------------------------------------------------------------------
    # 4. Scouting (Consider First + Round 1-2 Burst Watch)
    # ------------------------------------------------------------------
    async def scout_mob(
        self,
        mob_keyword: str,
        mob_name: str,
        *,
        target_room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Always `consider` an unknown/strong mob first via CommandGate; block unready far-stronger fights."""
        if is_non_mob_entity(mob_name):
            return {
                "scouted": False,
                "consider_text": None,
                "allow_engage": False,
                "block_reason": "non_mob_entity",
                "danger": None,
                "readiness": {"ready": False, "reasons": ["non_mob_entity"]},
            }
        mob_row = self.db.conn.execute(
            "SELECT * FROM mobs WHERE LOWER(name) = LOWER(?)", (mob_name.strip(),)
        ).fetchone()
        consider_text = mob_row["consider_text"] if mob_row else None

        if not consider_text and not self.gate.is_on_cooldown(f"boss:consider:{mob_keyword.lower()}"):
            try:
                res = await self.gate.send(
                    f"consider {mob_keyword}",
                    cooldown_key=f"boss:consider:{mob_keyword.lower()}",
                )
                if res.outcome == "ok" and res.lines:
                    consider_text = "\n".join(strip_ansi(l) for l in res.lines).strip()
                    _, _, _, parsed_lvl = self.evaluate_consider(consider_text)
                    self.db.upsert_mob(
                        name=mob_name,
                        consider_text=consider_text,
                        mob_level=parsed_lvl,
                    )
            except FailedActionError:
                pass

        danger = self.compute_mob_danger(mob_name, room_key=target_room_key)
        readiness = self.check_readiness(mob_name, target_room_key=target_room_key)

        allow_engage = True
        block_reason: Optional[str] = None
        if danger.far_stronger or danger.is_boss_or_hard:
            if not readiness["ready"]:
                allow_engage = False
                block_reason = "; ".join(readiness["reasons"])

        return {
            "scouted": bool(consider_text),
            "consider_text": consider_text,
            "allow_engage": allow_engage,
            "block_reason": block_reason,
            "danger": danger,
            "readiness": readiness,
        }

    def check_early_combat_scout(
        self,
        *,
        rounds: int,
        round_damages: list[int],
        current_hp: int,
    ) -> tuple[bool, Optional[str]]:
        """In rounds 1-2, flee if observed burst exceeds safe HP budget."""
        if rounds > 2 or not round_damages or current_hp <= 0:
            return False, None
        max_seen = max(round_damages)
        # If a single early round takes >45% of remaining HP or 2*burst exceeds current HP
        if max_seen > current_hp * 0.45 or (current_hp < 2 * max_seen and max_seen >= 20):
            return True, f"scout_burst_exceeded_budget:round={rounds},burst={max_seen},hp={current_hp}"
        return False, None

    # ------------------------------------------------------------------
    # 5. Boss Fight Persistence & Killer-Room Danger Flagging
    # ------------------------------------------------------------------
    def record_fight_outcome(
        self,
        *,
        mob_name: str,
        outcome: str,
        room_key: Optional[str] = None,
        room_vnum: Optional[int] = None,
        area: Optional[str] = None,
        round_damages: Optional[list[int]] = None,
        special_attacks: Optional[list[str]] = None,
        rounds: int = 0,
        loot: Optional[list[str]] = None,
        notes: Optional[str] = None,
    ) -> Optional[int]:
        """Persist hard/boss fights to `boss_fights` and mark killer-boss rooms dangerous."""
        st = self.db.get_character_state()
        r_key = room_key or st.get("room_key")
        damages = [int(x) for x in (round_damages or [])]
        max_burst = max(damages) if damages else 0
        avg_dpr = (sum(damages) / len(damages)) if damages else 0.0
        hp_scale = self._effective_hp_scale(st)

        mob_row = self.db.conn.execute(
            "SELECT mob_level, consider_text FROM mobs WHERE LOWER(name) = LOWER(?)",
            (mob_name.strip(),),
        ).fetchone()
        mob_lvl = mob_row["mob_level"] if mob_row else None
        consider_txt = mob_row["consider_text"] if mob_row else None
        tier, _, far_stronger, _ = self.evaluate_consider(consider_txt)

        mob_low = mob_name.strip().lower()
        is_ladder_mob = any(k in mob_low for k in self.KEEP_LADDER_DEFAULTS)
        if is_ladder_mob:
            self.adapt_ladder_gate_from_outcome(mob_name, outcome)

        burst_boss = (
            max_burst >= max(15, int(hp_scale * 0.20))
            if hp_scale is not None
            else (max_burst >= 15)
        )
        is_boss_fight = bool(
            outcome in ("death", "fled")
            or bool(special_attacks)
            or far_stronger
            or burst_boss
        )
        if not is_boss_fight:
            return None

        row_id = self.db.insert_boss_fight(
            mob_name=mob_name,
            outcome=outcome,
            clock_ts=self._now_utc(),
            room_key=r_key,
            room_vnum=room_vnum if room_vnum is not None else st.get("room_vnum"),
            area=area or st.get("room_area"),
            mob_level=mob_lvl,
            round_damages=damages,
            max_burst=max_burst,
            avg_dpr=avg_dpr,
            special_attacks=special_attacks or [],
            rounds=rounds,
            loot=loot or [],
            consider_text=consider_txt,
            player_level=st.get("level"),
            player_max_hp=st.get("hp_max"),
            gear_score=self._current_gear_score(),
            notes=notes or f"tier={tier}",
        )

        if outcome == "death" and r_key:
            self.db.flag_room_dangerous(r_key, f"killer_boss:{mob_name}")
            boss_rooms = self.db.get_kv("boss_danger_rooms", {}) or {}
            boss_rooms[r_key] = mob_name
            self.db.set_kv("boss_danger_rooms", boss_rooms)

        if self.db.get_mob_encounters(mob_name, limit=1):
            self.compute_mob_danger(
                mob_name,
                area=area or st.get("room_area"),
                room_key=r_key,
            )
        else:
            # Legacy sync when record_fight_outcome is invoked directly without mob_encounters
            existing_ds = self.db.get_mob_danger_stats(mob_name)
            deaths = int(existing_ds["deaths"]) if existing_ds else 0
            flees = int(existing_ds["flees"]) if existing_ds else 0
            victories = int(existing_ds["victories"]) if existing_ds else 0
            if outcome == "death":
                deaths += 1
            elif outcome in ("fled", "flee"):
                flees += 1
            elif outcome == "victory":
                victories += 1

            dscore = (
                max(5.0, (max_burst / float(hp_scale)) * 10.0)
                if hp_scale
                else max(5.0, float(max_burst) * 0.5)
            )
            self.db.upsert_mob_danger_stats(
                mob_name=mob_name,
                danger_score=dscore,
                max_burst=max_burst,
                avg_dpr=avg_dpr,
                special_attacks=special_attacks or [],
                deaths=deaths,
                flees=flees,
                victories=victories,
                is_boss=True,
                notes=notes,
            )

        return row_id

    # ------------------------------------------------------------------
    # Hobgoblin Keep Ladder (`orc thief` -> `Gorstal` -> `Yigos`)
    # ------------------------------------------------------------------
    @staticmethod
    def _canonical_keep_mob(mob_name: str) -> str:
        low = mob_name.strip().lower()
        for k in ("orc thief", "gorstal", "yigos"):
            if k in low:
                return k
        return low

    def get_keep_ladder_gate(
        self, mob_name: str, class_name: Optional[str] = None
    ) -> int:
        canon = self._canonical_keep_mob(mob_name)
        default_gate = self.KEEP_LADDER_DEFAULTS.get(canon, 1)
        st = self.db.get_character_state()
        cls = (class_name or st.get("class_name") or "default").strip()
        row = self.db.get_ladder_gate(cls, canon)
        if row:
            return int(row["min_level"])
        return default_gate

    def adapt_ladder_gate_from_outcome(
        self,
        mob_name: str,
        outcome: str,
        class_name: Optional[str] = None,
    ) -> int:
        canon = self._canonical_keep_mob(mob_name)
        st = self.db.get_character_state()
        cls = (class_name or st.get("class_name") or "default").strip()
        char_lvl = int(st.get("level") or 1)
        cur_gate = self.get_keep_ladder_gate(canon, cls)
        new_gate = cur_gate
        out_low = outcome.strip().lower()
        if out_low in ("death", "fled", "flee", "loss"):
            new_gate = min(20, max(cur_gate + 1, char_lvl + 1))
        elif out_low == "victory" and char_lvl < cur_gate:
            new_gate = max(3, char_lvl)
        self.db.upsert_ladder_gate(
            class_name=cls,
            mob_name=canon,
            min_level=new_gate,
            outcome=out_low,
        )
        return new_gate

    def can_attempt_keep_mob(
        self,
        mob_name: str,
        target_room_key: Optional[str] = None,
        *,
        respect_readiness: bool = True,
    ) -> dict[str, Any]:
        st = self.db.get_character_state()
        lvl = int(st.get("level") or 1)
        cls = st.get("class_name")
        canon = self._canonical_keep_mob(mob_name)
        gate_lvl = self.get_keep_ladder_gate(canon, cls)
        if lvl < gate_lvl:
            return {
                "allowed": False,
                "reason": f"below_keep_ladder_gate:lvl={lvl}<gate={gate_lvl}",
                "gate_level": gate_lvl,
                "mob_name": canon,
                "readiness": None,
            }
        if respect_readiness:
            rd = self.check_readiness(mob_name, target_room_key=target_room_key)
            if not rd["ready"]:
                return {
                    "allowed": False,
                    "reason": f"not_ready:{','.join(rd['failed_checks'])}",
                    "gate_level": gate_lvl,
                    "mob_name": canon,
                    "readiness": rd,
                }
            return {
                "allowed": True,
                "reason": "keep_ladder_ready",
                "gate_level": gate_lvl,
                "mob_name": canon,
                "readiness": rd,
            }
        return {
            "allowed": True,
            "reason": "keep_ladder_gate_met",
            "gate_level": gate_lvl,
            "mob_name": canon,
            "readiness": None,
        }

    def select_keep_ladder_target(
        self, player_state: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Return next Hobgoblin Keep progression step (`orc thief` -> `Gorstal` -> `Yigos`)."""
        st = player_state if player_state is not None else self.db.get_character_state()
        lvl = int(st.get("level") or 1)
        cls = st.get("class_name")
        has_black_key = self.db.is_item_kept("a black key")

        gorstal_gate = self.get_keep_ladder_gate("gorstal", cls)
        yigos_gate = self.get_keep_ladder_gate("yigos", cls)

        if not has_black_key:
            if lvl >= gorstal_gate:
                chk = self.can_attempt_keep_mob("Gorstal", respect_readiness=True)
                if chk["allowed"]:
                    return {
                        "target": "Gorstal",
                        "stage": "gorstal",
                        "room_vnum_hint": 1707,
                        "gate_level": gorstal_gate,
                        "action": "engage_gorstal",
                    }
            return {
                "target": "orc thief",
                "stage": "orc_thief",
                "room_vnum_hint": 1607,
                "gate_level": self.get_keep_ladder_gate("orc thief", cls),
                "action": "hunt_orc_thief",
            }

        if lvl >= yigos_gate:
            chk_y = self.can_attempt_keep_mob("Yigos", respect_readiness=True)
            if chk_y["allowed"]:
                return {
                    "target": "Yigos",
                    "stage": "yigos",
                    "gate_level": yigos_gate,
                    "action": "engage_yigos",
                }
        return {
            "target": "Gorstal" if lvl >= gorstal_gate else "orc thief",
            "stage": "level_up_keep",
            "gate_level": yigos_gate,
            "action": "level_up_for_yigos",
        }

    def measure_ankheg_xp_per_kill(self) -> Optional[float]:
        """Return latest/average XP per Ankheg kill if recorded."""
        latest = self.db.conn.execute(
            "SELECT xp_gained FROM kill_history WHERE LOWER(mob_name) = 'ankheg' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if latest and latest["xp_gained"] is not None:
            return float(latest["xp_gained"])
        base = self.db.conn.execute(
            "SELECT avg_xp FROM mob_xp_baselines WHERE LOWER(mob_name) = 'ankheg' LIMIT 1"
        ).fetchone()
        if base and base["avg_xp"] is not None:
            return float(base["avg_xp"])
        clog = self.db.conn.execute(
            "SELECT xp_gained FROM combat_logs WHERE LOWER(mob_name) = 'ankheg' AND result = 'victory' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if clog and clog["xp_gained"] is not None:
            return float(clog["xp_gained"])
        return None

    def can_farm_ankheg(self, player_state: Optional[dict[str, Any]] = None) -> tuple[bool, str]:
        """Allow intentional Ankheg farming only at >=30 with full readiness and worthwhile XP."""
        st = player_state if player_state is not None else self.db.get_character_state()
        lvl = int(st.get("level") or 1)
        if lvl < self.ankheg_farm_min_level:
            return False, f"level_{lvl}_below_{self.ankheg_farm_min_level}"

        ank_room = self.db.conn.execute(
            """
            SELECT room_key FROM rooms
            WHERE LOWER(aggro_mob_name) = 'ankheg' OR LOWER(danger_reason) LIKE '%ankheg%'
            LIMIT 1
            """
        ).fetchone()
        if not ank_room:
            ank_room = self.db.conn.execute(
                "SELECT room_key FROM mob_spawns WHERE LOWER(mob_name) = 'ankheg' LIMIT 1"
            ).fetchone()
        ank_room_key = ank_room["room_key"] if ank_room else st.get("room_key")

        rd = self.check_readiness("Ankheg", target_room_key=ank_room_key)
        if not rd["ready"]:
            return False, f"ankheg_not_ready:{','.join(rd['failed_checks'])}"

        latest = self.db.conn.execute(
            "SELECT xp_gained FROM kill_history WHERE LOWER(mob_name) = 'ankheg' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        base = self.db.conn.execute(
            "SELECT avg_xp, samples FROM mob_xp_baselines WHERE LOWER(mob_name) = 'ankheg' LIMIT 1"
        ).fetchone()
        if latest:
            latest_xp = float(latest["xp_gained"] or 0)
            if latest_xp <= 0:
                return False, "ankheg_zero_xp_per_kill"
            if base and int(base["samples"] or 0) >= 2 and float(base["avg_xp"] or 0) > 0:
                if latest_xp < float(base["avg_xp"]) * 0.65:
                    return False, "ankheg_repeat_kill_xp_penalty"

        return True, "ankheg_farming_ready"

    # ------------------------------------------------------------------
    # Adaptive Ankheg Farm (Lv14-22, >=5 heals, no-flee, XP collapse stop)
    # ------------------------------------------------------------------
    def get_ankheg_farm_window(self) -> tuple[int, int]:
        saved = self.db.get_kv("ankheg_farm_window")
        lo = int(saved.get("min_level", self.ankheg_farm_window_min)) if isinstance(saved, dict) else self.ankheg_farm_window_min
        hi = int(saved.get("max_level", self.ankheg_farm_window_max)) if isinstance(saved, dict) else self.ankheg_farm_window_max
        stats = self.db.get_farm_stats("Ankheg", limit=15)
        for row in stats:
            lvl = row.get("char_level")
            if lvl is None:
                continue
            lvl_i = int(lvl)
            out = str(row.get("outcome") or "").lower()
            stop_r = str(row.get("stop_reason") or "").lower()
            kills = max(1, int(row.get("kills") or 0))
            heals = int(row.get("heals_used") or 0)
            if out in ("death", "died") or (heals / kills) > 3.5:
                lo = min(hi, max(lo, lvl_i + 1))
            elif "xp_collapsed" in stop_r or "xp_penalty" in stop_r:
                if lvl_i >= lo + 3:
                    hi = max(lo + 1, min(hi, lvl_i))
        return lo, hi

    def count_carried_heals(self) -> int:
        rows = self.db.get_all_consumables(include_empty=False, role="healing")
        order_ok = bool(self.db.get_character_state().get("order_member"))
        char_name = (self.db.get_character_state().get("char_name") or "Player").strip()
        total = 0
        for r in rows:
            if bool(r.get("order_only")) and not order_ok:
                continue
            if not bool(r.get("identified")):
                continue
            if str(r.get("item_type") or "").lower() == "scroll":
                req = self.db.get_scroll_requirement(r["item_key"], char_name)
                if req and req.get("result") == "too_complex":
                    continue
            total += int(r.get("count") or 0) * max(1, int(r.get("uses") or 1))
        return total

    def evaluate_ankheg_farm_readiness(
        self,
        *,
        min_heals: Optional[int] = None,
        accept_corpse_risk: Optional[bool] = None,
        player_state: Optional[dict[str, Any]] = None,
        target_room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        st = player_state if player_state is not None else self.db.get_character_state()
        lvl = int(st.get("level") or 1)
        hp_cur = int(st.get("hp_cur") or 0)
        res_cur = int(st.get("resource_cur") or 0)
        res_max = int(st.get("resource_max") or 0)

        min_lvl, max_lvl = self.get_ankheg_farm_window()
        req_heals = int(min_heals if min_heals is not None else self.ankheg_farm_min_heals)
        heals_carried = self.count_carried_heals()
        corpse_ok = (
            bool(accept_corpse_risk)
            if accept_corpse_risk is not None
            else bool(self.db.get_kv("ankheg_accept_corpse_risk", True))
        )

        failed: list[str] = []
        if lvl < min_lvl or lvl > max_lvl:
            failed.append(f"level_{lvl}_outside_{min_lvl}_{max_lvl}")

        danger = self.compute_mob_danger("Ankheg", area="Hobgoblin Keep", room_key=target_room_key)
        min_hp_req = max(1, 4 * int(danger.expected_burst or 15))
        if hp_cur < min_hp_req:
            failed.append(f"hp_{hp_cur}_below_4x_burst_{min_hp_req}")

        if res_max > 0 and res_cur < res_max:
            failed.append(f"resource_{res_cur}_below_full_{res_max}")

        active_buffs = {str(b).lower() for b in (self.db.get_kv("active_buffs", []) or [])}
        if self.skills is not None and hasattr(self.skills, "build_combat_rotation"):
            rot = self.skills.build_combat_rotation()
            req_buffs = list(getattr(rot, "pre_combat_buffs", []) or [])
            if self._missing_required_buffs(req_buffs, active_buffs):
                failed.append("buffs_not_applied")

        if heals_carried < req_heals:
            failed.append(f"heals_{heals_carried}_below_{req_heals}")

        if not corpse_ok:
            failed.append("corpse_risk_not_accepted")

        if target_room_key:
            t_exits = self.db.get_room_exits(target_room_key)
            if not any(
                e.get("verified") and not e.get("is_locked") and not e.get("blocked_reason")
                for e in t_exits
            ):
                failed.append("no_verified_exit")

        latest = self.db.conn.execute(
            "SELECT xp_gained FROM kill_history WHERE LOWER(mob_name) = 'ankheg' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        base = self.db.conn.execute(
            "SELECT avg_xp, samples FROM mob_xp_baselines WHERE LOWER(mob_name) = 'ankheg' LIMIT 1"
        ).fetchone()
        if latest:
            latest_xp = float(latest["xp_gained"] or 0)
            if latest_xp <= 0:
                failed.append("ankheg_xp_collapsed_zero")
            elif base and int(base["samples"] or 0) >= 2 and float(base["avg_xp"] or 0) > 0:
                if latest_xp < float(base["avg_xp"]) * 0.65:
                    failed.append("ankheg_xp_collapsed_penalty")

        return {
            "ready": len(failed) == 0,
            "failed_checks": failed,
            "window": (min_lvl, max_lvl),
            "heals_carried": heals_carried,
            "min_heals": req_heals,
            "min_hp_required": min_hp_req,
        }

    async def run_ankheg_farm_cycle(
        self,
        *,
        combat_fn: Optional[Callable[[], Any]] = None,
        enter_cmd: str = "east",
        exit_cmd: str = "west",
        mapper: Optional[Any] = None,
        min_heals: Optional[int] = None,
        max_kills: int = 10,
        accept_corpse_risk: bool = True,
    ) -> dict[str, Any]:
        """Farm Ankheg: enter -> fight (NO flee; heal at flee_hp) -> leave -> repeat until XP collapse or <5 heals."""
        req_heals = int(min_heals if min_heals is not None else self.ankheg_farm_min_heals)
        st0 = self.db.get_character_state()
        readiness = self.evaluate_ankheg_farm_readiness(
            min_heals=req_heals,
            accept_corpse_risk=accept_corpse_risk,
            player_state=st0,
        )
        if not readiness["ready"]:
            return {
                "ran": False,
                "kills": 0,
                "xp_gained": 0,
                "stop_reason": ",".join(readiness["failed_checks"]),
                "readiness": readiness,
            }

        if combat_fn is None:
            return {
                "ran": False,
                "kills": 0,
                "xp_gained": 0,
                "outcome": "failed",
                "stop_reason": "missing_combat_callback",
                "readiness": readiness,
            }

        start_ts = self._clock()
        kills = 0
        total_xp = 0
        total_hp_lost = 0
        heals_used = 0
        stop_reason = "max_kills_reached"
        outcome = "completed"
        variety_needed = False

        for _ in range(max_kills):
            iter_readiness = self.evaluate_ankheg_farm_readiness(
                min_heals=req_heals,
                accept_corpse_risk=accept_corpse_risk,
                player_state=self.db.get_character_state(),
            )
            if not iter_readiness["ready"]:
                if any(c.startswith("heals_") for c in iter_readiness["failed_checks"]):
                    stop_reason = f"heals_below_{req_heals}"
                else:
                    stop_reason = ",".join(iter_readiness["failed_checks"])
                break

            # Enter Ankheg room
            if mapper is not None:
                ok_in, _ = await mapper.step_move(enter_cmd)
                if not ok_in:
                    stop_reason = "enter_failed"
                    break
            else:
                try:
                    res_in = await self.gate.send(enter_cmd, cooldown_key="farm:ankheg:enter")
                    if res_in.outcome != "ok":
                        stop_reason = "enter_failed"
                        break
                except FailedActionError:
                    stop_reason = "enter_failed"
                    break

            maybe_coro = combat_fn()
            if hasattr(maybe_coro, "__await__"):
                fight_res = await maybe_coro
            else:
                fight_res = maybe_coro
            if not isinstance(fight_res, dict):
                outcome = "invalid_combat_result"
                stop_reason = "invalid_combat_result"
                break

            # Enforce survival heal if combat callback didn't heal yet and HP dropped
            surv = self.decide_survival_action(mob_name="Ankheg", allow_flee=False)
            if surv["action"] == "heal" and surv.get("heal_option"):
                try:
                    hres = await self.gate.send(
                        surv["heal_option"]["command"],
                        cooldown_key="farm:ankheg:heal",
                    )
                    if hres.outcome == "ok":
                        heals_used += 1
                        if surv["heal_option"].get("item_key"):
                            self.db.decrement_consumable(surv["heal_option"]["item_key"], 1)
                except FailedActionError:
                    pass

            f_out = str(fight_res.get("outcome") or "").strip().lower()
            total_xp += int(fight_res.get("xp") or 0)
            total_hp_lost += int(fight_res.get("hp_lost") or 0)
            heals_used += int(fight_res.get("heals_used") or 0)

            if not f_out:
                outcome = "unconfirmed"
                stop_reason = "fight_unconfirmed"
                break
            if f_out == "death":
                outcome = "death"
                stop_reason = "character_died"
                break
            if f_out != "victory":
                outcome = f_out
                stop_reason = f"fight_{f_out}"
                break

            kills += 1

            # Exit Ankheg room safely after each kill
            exit_ok = False
            if mapper is not None:
                exit_ok, _ = await mapper.step_move(exit_cmd)
            else:
                try:
                    res_out = await self.gate.send(exit_cmd, cooldown_key="farm:ankheg:exit")
                    exit_ok = res_out.outcome == "ok"
                except FailedActionError:
                    exit_ok = False
            if not exit_ok:
                outcome = "exit_failed"
                stop_reason = "exit_failed"
                break

            # Check repeat-kill XP collapse
            base = self.db.conn.execute(
                "SELECT avg_xp, samples FROM mob_xp_baselines WHERE LOWER(mob_name) = 'ankheg' LIMIT 1"
            ).fetchone()
            kill_xp = int(fight_res.get("xp") or 0)
            if kill_xp <= 0 and fight_res.get("xp") is not None:
                stop_reason = "xp_collapsed_zero"
                variety_needed = True
                break
            if base and int(base["samples"] or 0) >= 2 and float(base["avg_xp"] or 0) > 0:
                if kill_xp > 0 and float(kill_xp) < float(base["avg_xp"]) * 0.65:
                    stop_reason = "xp_collapsed_penalty"
                    variety_needed = True
                    break

        elapsed = max(1.0, self._clock() - start_ts)
        self.db.insert_farm_stat(
            mob_name="Ankheg",
            char_class=st0.get("class_name"),
            char_level=st0.get("level"),
            kills=kills,
            xp_gained=total_xp,
            duration_sec=elapsed,
            hp_lost=total_hp_lost,
            heals_used=heals_used,
            outcome=outcome,
            stop_reason=stop_reason,
            detail={"variety_needed": variety_needed},
        )
        new_min, new_max = self.get_ankheg_farm_window()
        self.db.set_kv("ankheg_farm_window", {"min_level": new_min, "max_level": new_max})
        return {
            "ran": True,
            "kills": kills,
            "xp_gained": total_xp,
            "hp_lost": total_hp_lost,
            "heals_used": heals_used,
            "outcome": outcome,
            "stop_reason": stop_reason,
            "variety_needed": variety_needed,
            "window": (new_min, new_max),
        }

    def is_room_safe_to_enter(self, room_key: str) -> tuple[bool, Optional[str]]:
        """Allow entering a killer-boss or entry-aggro room ONLY if readiness/farming gate passes."""
        room = self.db.get_room(room_key)
        if not room:
            return True, None
        is_entry_hazard = bool(room.get("aggro_on_entry")) or (
            "ankheg" in str(room.get("aggro_mob_name") or "").lower()
            or "ankheg" in str(room.get("danger_reason") or "").lower()
        )
        if is_entry_hazard:
            ok_farm, farm_reason = self.can_farm_ankheg()
            if ok_farm:
                return True, "ankheg_farming_approved"
            return False, f"entry_aggro_hazard:{farm_reason}"
        if not room.get("dangerous"):
            return True, None
        boss_rooms = self.db.get_kv("boss_danger_rooms", {}) or {}
        boss_name = boss_rooms.get(room_key)
        if not boss_name:
            return False, "non_boss_dangerous_room"
        rd = self.check_readiness(boss_name, target_room_key=room_key)
        if rd["ready"]:
            return True, None
        return False, f"boss_room_unready:{boss_name}"

    # ------------------------------------------------------------------
    # 6. Consumables (Potions / Scrolls — Identified Only)
    # ------------------------------------------------------------------
    @staticmethod
    def classify_consumable_effects(
        item_type: Optional[str],
        stats_or_text: str,
    ) -> tuple[str, list[str]]:
        """Classify potion/scroll into 'healing', 'buff', or 'unknown' from identify text."""
        low = stats_or_text.lower()
        found_effects: list[str] = []
        is_heal = False
        is_buff = False

        for kw in HEAL_EFFECT_KEYWORDS:
            if kw in low:
                found_effects.append(kw)
                is_heal = True
        for kw in BUFF_EFFECT_KEYWORDS:
            if kw in low:
                found_effects.append(kw)
                is_buff = True

        if is_heal:
            return "healing", list(dict.fromkeys(found_effects))
        if is_buff:
            return "buff", list(dict.fromkeys(found_effects))
        return "other", list(dict.fromkeys(found_effects))

    def register_consumable_from_identify(
        self,
        *,
        item_name: str,
        keyword: str,
        item_type: str,
        raw_text: str,
        count: int = 1,
        identified: bool = True,
    ) -> dict[str, Any]:
        itype = item_type.strip().lower()
        item_key = re.sub(r"[^a-z0-9]+", "_", item_name.strip().lower()).strip("_") or keyword.lower()
        if not identified:
            self.db.upsert_consumable(
                item_key=item_key,
                item_name=item_name,
                keyword=keyword.strip().lower(),
                item_type=itype,
                role="unidentified",
                effects=[],
                count=count,
                identified=False,
                raw_text=raw_text,
            )
            return {"item_key": item_key, "role": "unidentified", "identified": False, "count": count}

        role, effects = self.classify_consumable_effects(itype, raw_text)
        self.db.upsert_consumable(
            item_key=item_key,
            item_name=item_name,
            keyword=keyword.strip().lower(),
            item_type=itype,
            role=role,
            effects=effects,
            count=count,
            identified=True,
            raw_text=raw_text,
        )
        return {
            "item_key": item_key,
            "role": role,
            "effects": effects,
            "identified": True,
            "count": count,
        }

    async def use_consumable(
        self,
        role: str,
        *,
        preferred_keyword: Optional[str] = None,
    ) -> dict[str, Any]:
        """Use an identified potion or scroll of role ('healing' or 'buff') and decrement count."""
        target_role = role.strip().lower()
        st = self.db.get_character_state()
        if bool(st.get("in_combat")) and target_role in ("mana_restore", "psi_restore", "mana", "psi"):
            return {"used": False, "reason": "mana_psi_restore_prefight_only"}

        if self.supplies is not None and not preferred_keyword:
            sup_res = await self.supplies.use_consumable(target_role, in_combat=bool(st.get("in_combat")))
            if sup_res.get("used") and self.run_analyzer is not None:
                self.run_analyzer.record_consumable_used()
                if target_role == "healing":
                    self.run_analyzer.record_heal_cast()
            return sup_res

        candidates = self.db.get_consumables(role=target_role, identified_only=True)
        if preferred_keyword:
            pref_low = preferred_keyword.strip().lower()
            matching = [c for c in candidates if pref_low == c["keyword"].lower() or pref_low in c["item_name"].lower()]
            if not matching:
                return {"used": False, "reason": "consumable_not_identified_or_missing"}
            candidates = matching

        if not candidates:
            return {"used": False, "reason": f"no_identified_{target_role}_consumable"}

        item = candidates[0]
        if self.supplies is not None and preferred_keyword:
            sup_res = await self.supplies.use_consumable(item["item_key"], in_combat=bool(st.get("in_combat")))
            if sup_res.get("used") and self.run_analyzer is not None:
                self.run_analyzer.record_consumable_used()
                if target_role == "healing":
                    self.run_analyzer.record_heal_cast()
            return sup_res

        verb = "quaff" if item["item_type"] == "potion" else ("recite" if item["item_type"] == "scroll" else None)
        if not verb:
            return {"used": False, "reason": f"unsupported_consumable_type:{item['item_type']}"}

        cmd = f"{verb} {item['keyword']}"
        cd_key = f"boss:consumable:{target_role}:{item['item_key']}"
        if self.gate.is_on_cooldown(cd_key):
            return {"used": False, "reason": "cooldown_active"}

        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"used": False, "reason": str(exc)}

        if res.outcome != "ok":
            return {"used": False, "reason": res.failure_reason or res.outcome}

        remaining = self.db.decrement_consumable(item["item_key"], 1)
        if self.run_analyzer is not None:
            self.run_analyzer.record_consumable_used()
            if target_role == "healing":
                self.run_analyzer.record_heal_cast()
        if target_role == "buff":
            buffs = list(self.db.get_kv("active_buffs", []) or [])
            try:
                effs = json.loads(item.get("effects_json") or "[]")
            except json.JSONDecodeError:
                effs = []
            for ef in effs or [item["item_name"]]:
                if ef not in buffs:
                    buffs.append(ef)
            self.db.set_kv("active_buffs", buffs)

        return {
            "used": True,
            "command": cmd,
            "item_key": item["item_key"],
            "role": target_role,
            "remaining_count": remaining,
        }

    async def apply_pre_combat_buffs(self) -> list[str]:
        """Cast class pre-combat buffs or consume identified buff potions/scrolls before a boss."""
        applied: list[str] = []
        active = list(self.db.get_kv("active_buffs", []) or [])
        if self.skills is not None and hasattr(self.skills, "build_combat_rotation"):
            rot = self.skills.build_combat_rotation()
            for cmd in getattr(rot, "pre_combat_buffs", []) or []:
                cd_key = f"boss:buff:{re.sub(r'[^a-z0-9]+', '_', cmd.lower())}"
                if self.gate.is_on_cooldown(cd_key):
                    continue
                try:
                    res = await self.gate.send(cmd, cooldown_key=cd_key)
                    if res.outcome == "ok":
                        applied.append(cmd)
                        if cmd not in active:
                            active.append(cmd)
                except FailedActionError:
                    continue
        if not applied:
            c_res = await self.use_consumable("buff")
            if c_res.get("used"):
                applied.append(str(c_res["command"]))
        if active:
            self.db.set_kv("active_buffs", active)
        return applied
