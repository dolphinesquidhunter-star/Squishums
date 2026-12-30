"""Hardened Combat & Anti-XP-Penalty Engine for Dawn of Demise (Python 3.10+ stdlib only).

Enforces all combat & survival rules:
1. Every combat command goes strictly through CommandGate; failed commands
   (not enough resource, wrong position, no target, unknown skill) are logged,
   placed on cooldown, and replaced by a different action (never repeated blindly).
2. Parses both normal and combat prompts, enemy condition lines, damage lines,
   and mid-fight mob arrivals; tracks HP%, resource%, enemy count, and round timing.
3. Flees ONLY on life-or-death thresholds (default HP < 35% or outnumbered >= 2),
   reading `help wimpy` and `help flee` first.
4. Refills `bp` early for Vampires/Demons using class-learned methods (e.g. `absorb`
   from combat logs & help files) and never spends `bp` to/below safety buffer.
5. Triggers 15-minute corpse recovery timer + shortest-path / supplication on death.
6. Detects repeat-kill XP penalty against `mob_xp_baselines`, runs an alignment-safe
   ~25-mob variety cycle, re-tests the main target, and logs XP recovery in `variety_cycles`.
7. Delegates hunger and thirst exclusively to `SurvivalPlanner` (Prompt 4).
8. Persists every fight to `combat_logs`.
"""

from __future__ import annotations

import logging
import math
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from dod_bot_pkg.catalogue import CatalogueManager, is_coin_text, is_non_aggro_known_mob
from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase, normalize_mob_identity, valid_utc_epoch
from dod_bot_pkg.parser import (
    FOE_NEARLY_DEAD_RE,
    FUMBLE_RE,
    HALLUC_RE,
    LIGHT_OUT_RE,
    STUN_HOLD_SEC,
    ParsedEvent,
    StreamParser,
    classify_combat_event,
    COMBAT_HEAL_RE,
    COMBAT_REGEN_RE,
    COMBAT_SKILL_FAIL_RE,
    strip_ansi,
)
from dod_bot_pkg.survival import SurvivalPlanner

logger = logging.getLogger("dod_combat")

_BUFF_WEAR_OFF_RE = re.compile(
    r"^(?:the\s+|your\s+)?(.+?)\s+(?:spell\s+)?(?:wears\s+off|fades\s+away)\.?$|"
    r"^you\s+(?:feel\s+less|no\s+longer\s+feel)\s+(.+?)\.?$",
    re.IGNORECASE,
)

_DEBUFF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "poison",
        re.compile(
            r"(?:you\s+(?:are|feel)\s+(?:very\s+)?poison(?:ed)?|"
            r"you\s+feel\s+very\s+sick|"
            r"you\s+shiver\s+and\s+suffer(?:\s+from\s+poison)?|"
            r"you\s+shiver\s+from\s+poison|"
            r"you\s+are\s+sickened\s+by\s+poison)",
            re.IGNORECASE,
        ),
    ),
    (
        "blind",
        re.compile(
            r"(?:you\s+(?:have\s+been\s+|are\s+)blinded|"
            r"you\s+can't\s+see\s+a\s+thing|"
            r"everything\s+goes\s+dark)",
            re.IGNORECASE,
        ),
    ),
    (
        "curse",
        re.compile(
            r"(?:you\s+feel\s+(?:very\s+)?unclean|"
            r"you\s+feel\s+cursed|"
            r"a\s+dark\s+curse\s+settles|"
            r"you\s+are\s+cursed)",
            re.IGNORECASE,
        ),
    ),
)

_DEBUFF_CURED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "poison",
        re.compile(
            r"(?:a\s+warm\s+feeling\s+runs\s+through\s+your\s+body|"
            r"you\s+are\s+no\s+longer\s+poisoned|"
            r"the\s+poison\s+(?:is\s+neutralized|fades))",
            re.IGNORECASE,
        ),
    ),
    (
        "blind",
        re.compile(
            r"(?:your\s+vision\s+returns|you\s+can\s+see\s+again|no\s+longer\s+blind)",
            re.IGNORECASE,
        ),
    ),
    (
        "curse",
        re.compile(
            r"(?:you\s+feel\s+much\s+better|"
            r"the\s+curse\s+(?:is\s+lifted|has\s+been\s+removed)|"
            r"no\s+longer\s+cursed)",
            re.IGNORECASE,
        ),
    ),
)

_CURE_SPELL_MAP: dict[str, str] = {
    "poison": "cure poison",
    "blind": "cure blindness",
    "curse": "remove curse",
}


_MOB_IMMUNITY_PATTERNS: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    (
        "immune",
        re.compile(
            r"^(.+?)\s+is\s+(?:completely\s+)?immune\s+to\s+(?:your\s+)?([^.!]+?)[.!]?$",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        "unaffected",
        re.compile(
            r"^(.+?)\s+(?:is|seems)\s+(?:completely\s+)?unaffected\s+by\s+(?:your\s+)?([^.!]+?)[.!]?$",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        "resist",
        re.compile(
            r"^(.+?)\s+resists\s+(?:your\s+)?([^.!]+?)[.!]?$",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        "unaffected",
        re.compile(
            r"^your\s+(.+?)\s+has\s+no\s+effect\s+on\s+([^.!]+?)[.!]?$",
            re.IGNORECASE,
        ),
        True,  # group 1 = spell/what, group 2 = mob
    ),
)
_MOB_GENERIC_UNAFFECTED_RE = re.compile(
    r"^(.+?)\s+(?:is|seems)\s+(?:completely\s+)?unaffected[.!]?$",
    re.IGNORECASE,
)

_PIERCE_WEAPON_TYPES = frozenset({"pierce", "dagger", "dirk", "stiletto", "knife"})
_FOE_NEARLY_DEAD_RE = FOE_NEARLY_DEAD_RE
_UTC_EPOCH_FLOOR: float = 1_000_000_000.0
_FAKE_UTC_OFFSET: float = 1_700_000_000.0


@dataclass(frozen=True)
class CombatConfig:
    flee_hp_pct: float = 0.40
    outnumbered_threshold: int = 2
    bp_early_refill_pct: float = 0.40
    xp_penalty_ratio: float = 0.65
    xp_baseline_min_samples: int = 2
    variety_kill_target: int = 25


@dataclass
class CombatActionSpec:
    command_template: str  # e.g. "cast 'fireball' {target}" or "kill {target}"
    cooldown_key: str
    resource_cost: int = 0
    requires_bp_safe: bool = True
    requires_in_combat: bool = False
    requires_out_of_combat: bool = False
    requires_pierce_weapon: bool = False
    skill_name: Optional[str] = None
    min_pos: Optional[str] = None
    required_style: Optional[str] = None

    def format_cmd(self, target: str) -> str:
        if "{target}" in self.command_template:
            return self.command_template.format(target=target).strip()
        return f"{self.command_template} {target}".strip() if target else self.command_template


@dataclass
class ActiveFightState:
    mob_name: str
    target_keyword: str
    room_key: Optional[str]
    room_vnum: Optional[int]
    area: Optional[str]
    start_ts: float
    last_round_ts: float
    enemies: set[str] = field(default_factory=set)
    actions: list[str] = field(default_factory=list)
    failed_actions: set[str] = field(default_factory=set)
    rounds: int = 0
    round_timings: list[float] = field(default_factory=list)
    damage_dealt_events: int = 0
    damage_taken: int = 0
    resource_type: Optional[str] = None
    resource_used: int = 0
    resource_gained: int = 0
    last_condition: Optional[str] = None
    xp_gained: int = 0
    last_action_cmd: Optional[str] = None
    last_action_line: Optional[str] = None
    round_damages: list[int] = field(default_factory=list)
    max_burst: int = 0
    special_attacks: list[str] = field(default_factory=list)
    loot_items: list[str] = field(default_factory=list)
    corpse_items: list[str] = field(default_factory=list)
    observation_source: str = "live"
    player_level_snapshot: Optional[int] = None
    player_max_hp_snapshot: Optional[int] = None
    gear_score_snapshot: Optional[float] = None
    weapon_type_snapshot: Optional[str] = None
    equipped_count_snapshot: Optional[int] = None
    mob_level_snapshot: Optional[int] = None
    consider_text_snapshot: Optional[str] = None
    xp_observed: bool = False
    hp_samples_observed: int = 0
    duration_measurable: bool = True
    identity_confirmed: bool = True
    kill_seen: bool = False
    # Phase 2C combat round observation & attribution state
    encounter_uid: str = ""
    current_round_num: int = 1
    current_round_events: list[dict[str, Any]] = field(default_factory=list)
    round_records: list[dict[str, Any]] = field(default_factory=list)
    post_kill_events: list[dict[str, Any]] = field(default_factory=list)
    all_fight_events: list[dict[str, Any]] = field(default_factory=list)
    event_seq: int = 0
    round_start_hp: Optional[int] = None
    round_start_hp_max: Optional[int] = None
    round_start_res: Optional[int] = None
    round_start_res_type: Optional[str] = None
    round_attackers: set[str] = field(default_factory=set)
    clean_round_damages: list[int] = field(default_factory=list)
    clean_damage_taken: int = 0
    clean_max_burst: int = 0
    clean_rounds_count: int = 0
    confounded_rounds_count: int = 0
    healing_observed: bool = False
    regen_observed: bool = False
    dot_observed: bool = False
    multi_opponent_observed: bool = False
    has_unflushed_incoming_before_kill: bool = False
    round_worst: int = 0
    failed_flees: int = 0
    add_phase: bool = False
    primary_mob_name: str = ""
    flee_attempted: bool = False


class CombatEngine:
    """Autonomous, log-driven SMAUG combat engine backed by CommandGate + SQLite."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        survival: SurvivalPlanner,
        catalogue: Optional[CatalogueManager] = None,
        config: Optional[CombatConfig] = None,
        clock: Optional[Callable[[], float]] = None,
        on_fight_finished: Optional[Callable[[dict[str, Any]], None]] = None,
        bosses: Optional[Any] = None,
        blood: Optional[Any] = None,
        ladder: Optional[Any] = None,
        knat_survey: Optional[Any] = None,
        supplies: Optional[Any] = None,
        run_analyzer: Optional[Any] = None,
        trusted_players: Optional[Any] = None,
        equipment: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        area_readiness: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        default_observation_source: str = "replay",
        persistent_knowledge: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.persistent_knowledge = persistent_knowledge or db
        self.gate = gate
        self.survival = survival
        self.catalogue = catalogue or CatalogueManager(
            db=db, gate=gate, survival=survival, clock=clock
        )
        self.config = config or CombatConfig()
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self.default_observation_source = (
            str(default_observation_source or "replay").strip().lower() or "replay"
        )
        self._active_observation_source: Optional[str] = None
        self.on_fight_finished = on_fight_finished
        self.bosses = bosses
        self.blood = blood
        self.ladder = ladder
        self.knat_survey = knat_survey
        self.supplies = supplies
        self.run_analyzer = run_analyzer
        self.equipment = equipment
        self.knowledge = knowledge
        self.area_readiness = area_readiness
        self.world_intel = world_intel
        self.trusted_players: frozenset[str] = frozenset(
            str(p).strip().lower() for p in (trusted_players or ()) if str(p).strip()
        )
        self.parser = StreamParser()

        self.active_fight: Optional[ActiveFightState] = None
        self.last_victory_info: Optional[dict[str, Any]] = None
        self.hunger_pending: bool = False
        self.thirst_pending: bool = False
        self.last_hp_pct: float = 1.0
        self.last_resource_pct: float = 1.0
        self._death_analyzed_this_fight: bool = False
        self._recent_fight_lines: list[str] = []
        self._wait_state_until: float = 0.0
        self._last_dispatched_cmd: Optional[str] = None
        self._last_finalized_encounter: Optional[dict[str, Any]] = None
        self._streamed_raw_counts: Counter[str] = Counter()
        self._pending_disarm_weapon: Optional[str] = None
        self._target_refusal_counts: dict[str, int] = {}
        self._maul_flee_pending: bool = False
        self.stunned_until: float = 0.0
        self.light_out: bool = False
        self.hallucinating_until: float = 0.0
        self.last_fled_mob: Optional[dict[str, Any]] = None
        self._last_mob_departure: Optional[dict[str, Any]] = None
        self.integration: Optional[Any] = None

    def reset_transient_state(self) -> None:
        """Reset transient per-character/session in-memory fight caches safely."""
        self.parser = StreamParser()
        self.active_fight = None
        self.last_victory_info = None
        self.hunger_pending = False
        self.thirst_pending = False
        self.last_hp_pct = 1.0
        self.last_resource_pct = 1.0
        self._death_analyzed_this_fight = False
        self._recent_fight_lines = []
        self._wait_state_until = 0.0
        self._last_dispatched_cmd = None
        self._last_finalized_encounter = None
        self._streamed_raw_counts.clear()
        self._pending_disarm_weapon = None
        self._target_refusal_counts.clear()
        self._maul_flee_pending = False
        self.stunned_until = 0.0
        self.light_out = False
        self.hallucinating_until = 0.0
        self.last_fled_mob = None
        self._last_mob_departure = None

    def get_documented_combat_guidance(
        self, mob_name: str, candidate_actions: list[str]
    ) -> dict[str, Any]:
        """Rank candidate combat actions against documented/verified mob immunities and vulnerabilities."""
        unified: dict[str, Any] = {}
        if self.knowledge is not None and hasattr(self.knowledge, "query_unified_guidance"):
            try:
                unified = self.knowledge.query_unified_guidance(
                    mob_name,
                    domain="combat_encounter",
                    entity_type="mob",
                    world_intel=self.world_intel,
                )
            except Exception:
                unified = {}
        repo_mob_prior: Optional[dict[str, Any]] = None
        try:
            from dod_bot_pkg.knowledge_access import get_repository_mob_prior

            repo_mob_prior = get_repository_mob_prior(self.persistent_knowledge, mob_name)
        except Exception:
            repo_mob_prior = None

        if self.world_intel is None:
            return {
                "mob_name": mob_name,
                "immunities": {str(x): "unified" for x in (unified.get("immune_actions") or [])},
                "vulnerabilities": {str(x): "unified" for x in (unified.get("vulnerable_actions") or [])},
                "prefer": [],
                "avoid": [],
                "neutral": list(candidate_actions),
                "verified_discovery_facts": list(unified.get("verified_facts") or []),
                "untested_claims": list(unified.get("untested_claims") or []),
                "avoid_mob": bool(unified.get("avoid_mob")),
                "uncertainty_flags": list(unified.get("uncertainty_flags") or []),
                "provenance_tier": unified.get("provenance_tier", "unverified"),
                "repository_mob_prior": repo_mob_prior,
            }
        res = dict(self.world_intel.get_combat_action_guidance(mob_name, candidate_actions))
        res["repository_mob_prior"] = repo_mob_prior
        for imm_item in unified.get("immune_actions") or []:
            imm_low = str(imm_item).strip().lower()
            if imm_low:
                res.setdefault("immunities", {})[imm_low] = str(unified.get("provenance_tier") or "documented")
                for act in candidate_actions:
                    if imm_low in str(act).lower() and not any(
                        (a.get("action") if isinstance(a, dict) else a) == act for a in res.setdefault("avoid", [])
                    ):
                        res["avoid"].append(act)
                        if act in res.get("neutral", []):
                            res["neutral"].remove(act)
        res["avoid_mob"] = bool(unified.get("avoid_mob"))
        res["uncertainty_flags"] = list(unified.get("uncertainty_flags") or [])
        res["provenance_tier"] = unified.get("provenance_tier", "unverified")
        if hasattr(self.world_intel, "get_discovery_guidance"):
            try:
                dg = self.world_intel.get_discovery_guidance(
                    entity_type="mob", entity_name=mob_name
                )
                ver_facts = [
                    f for f in (dg.get("verified_facts") or [])
                    if f.get("provenance") != "player_supplied"
                ]
                res["verified_discovery_facts"] = ver_facts
                res["untested_claims"] = list(dg.get("untested_claims") or [])
                for vf in ver_facts:
                    if str(vf.get("field_name") or "").lower() == "immunity":
                        val = str(vf.get("fact_value_json") or "").strip('"').lower()
                        for act in candidate_actions:
                            if val and val in str(act).lower() and act not in res.setdefault("avoid", []):
                                res["avoid"].append(act)
                                if act in res.get("prefer", []):
                                    res["prefer"].remove(act)
                                if act in res.get("neutral", []):
                                    res["neutral"].remove(act)
            except Exception:
                res.setdefault("verified_discovery_facts", [])
                res.setdefault("untested_claims", [])
        return res

    _MAUL_SEVERE_VERBS = frozenset(
        {
            "maul", "mauls",
            "mutilate", "mutilates",
            "disembowel", "disembowels",
            "eviscerate", "eviscerates",
            "massacre", "massacres",
            "obliterate", "obliterates",
            "annihilate", "annihilates",
        }
    )

    def handle_maul_event(
        self,
        *,
        room_key: Optional[str],
        mob_name: str,
        damage: Optional[int] = None,
        hp_max: Optional[int] = None,
        verb: Optional[str] = None,
        depth: int = 2,
        duration_sec: float = 900.0,
    ) -> dict[str, Any]:
        """Record a severe maul hit, quarantine room + unhubbed neighbors (depth 1-2), log lesson, and request flee."""
        verb_low = str(verb or "").strip().lower()
        dmg_ok = (
            damage is not None
            and hp_max is not None
            and int(hp_max) > 0
            and int(damage) >= int(math.ceil(0.35 * float(hp_max)))
        )
        verb_ok = verb_low in self._MAUL_SEVERE_VERBS and (
            damage is None
            or hp_max is None
            or int(hp_max) <= 0
            or int(damage) >= int(math.ceil(0.25 * float(hp_max)))
        )
        if not (dmg_ok or verb_ok):
            return {"triggered": False, "quarantined_rooms": [], "skipped_hubs": []}

        now_ts = self._now_utc()
        clean_mob = str(mob_name or "unknown mob").strip() or "unknown mob"
        if hasattr(self.db, "update_mob_combat_history"):
            self.db.update_mob_combat_history(
                clean_mob,
                mauled_delta=1,
                now_utc=now_ts,
            )

        quarantined: list[str] = []
        skipped_hubs: list[str] = []
        max_depth = max(0, min(2, int(depth)))
        if room_key and hasattr(self.db, "quarantine_room"):
            visited: set[str] = {str(room_key)}
            queue: list[tuple[str, int]] = [(str(room_key), 0)]
            while queue:
                rk_cur, d_cur = queue.pop(0)
                if hasattr(self.db, "is_room_protected_service_hub") and self.db.is_room_protected_service_hub(rk_cur):
                    if rk_cur not in skipped_hubs:
                        skipped_hubs.append(rk_cur)
                    continue
                ok_q = self.db.quarantine_room(
                    rk_cur,
                    duration_sec=duration_sec,
                    reason=f"mauled:{clean_mob}:d{d_cur}",
                    now_utc=now_ts,
                )
                if ok_q:
                    quarantined.append(rk_cur)
                if d_cur < max_depth and hasattr(self.db, "get_adjacent_room_keys"):
                    for nb in self.db.get_adjacent_room_keys(rk_cur):
                        if nb not in visited:
                            visited.add(nb)
                            queue.append((nb, d_cur + 1))

        area_scope = "unknown"
        if room_key:
            rm = self.db.get_room(str(room_key))
            if rm and rm.get("area"):
                area_scope = str(rm["area"]).strip().lower()
        mob_norm, _, _ = normalize_mob_identity(clean_mob)
        if hasattr(self.db, "upsert_process_lesson"):
            self.db.upsert_process_lesson(
                domain="combat",
                scope=area_scope or "global",
                lesson_key=f"maul_quarantine:{mob_norm or clean_mob.lower()}",
                trigger_condition=f"severe_maul_by:{clean_mob}",
                action={
                    "flee": True,
                    "quarantined_rooms": quarantined,
                    "skipped_hubs": skipped_hubs,
                    "depth": max_depth,
                },
                regressions_delta=1,
                evidence={
                    "mob_name": clean_mob,
                    "damage": damage,
                    "hp_max": hp_max,
                    "verb": verb_low or None,
                    "ts_utc": now_ts,
                },
            )
        self._maul_flee_pending = True
        return {
            "triggered": True,
            "mob_name": clean_mob,
            "quarantined_rooms": quarantined,
            "skipped_hubs": skipped_hubs,
        }

    def mark_streamed_line(self, raw_line: str) -> None:
        key = strip_ansi(str(raw_line or "")).strip()
        if key:
            self._streamed_raw_counts[key] += 1

    def consume_streamed_line(self, raw_line: str) -> bool:
        key = strip_ansi(str(raw_line or "")).strip()
        if not key:
            return False
        cnt = self._streamed_raw_counts.get(key, 0)
        if cnt <= 0:
            return False
        if cnt == 1:
            del self._streamed_raw_counts[key]
        else:
            self._streamed_raw_counts[key] = cnt - 1
        return True

    def inspect_line_events(self, raw_ansi: str, is_prompt_hint: bool = False) -> list[dict[str, Any]]:
        """Read-only event parse for lines already streamed through BotBrain.on_incoming_line."""
        clean = strip_ansi(raw_ansi).strip()
        if not clean:
            return []
        parser = StreamParser()
        evts = parser.feed_line(raw_ansi, is_prompt_hint=is_prompt_hint)
        out: list[dict[str, Any]] = []
        for evt in evts:
            if evt.kind == "combat_resist":
                imm = self._inspect_mob_immunity_line_readonly(evt.plain)
                out.append(imm if imm is not None else {"kind": evt.kind, **evt.data})
            elif evt.kind == "unknown" and self._inspect_mob_immunity_line_readonly(evt.plain) is not None:
                out.append(self._inspect_mob_immunity_line_readonly(evt.plain))  # type: ignore[arg-type]
            else:
                out.append({"kind": evt.kind, **evt.data})
        return out

    @staticmethod
    def _inspect_mob_immunity_line_readonly(plain_line: str) -> Optional[dict[str, Any]]:
        clean = strip_ansi(plain_line).strip()
        if not clean:
            return None
        for eff_type, pat, swapped in _MOB_IMMUNITY_PATTERNS:
            m = pat.match(clean)
            if m:
                what_raw = m.group(1) if swapped else m.group(2)
                mob_raw = m.group(2) if swapped else m.group(1)
                return {"kind": "mob_immunity", "mob_name": mob_raw.strip(), "damage_or_spell": what_raw.strip(), "effect_type": eff_type}
        m_gen = _MOB_GENERIC_UNAFFECTED_RE.match(clean)
        if m_gen:
            return {"kind": "mob_immunity", "mob_name": m_gen.group(1).strip(), "damage_or_spell": "magic", "effect_type": "unaffected"}
        return None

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
    # Rule 2 & Item 3: Read `help wimpy` & `help flee` before fleeing/wimpy
    # ------------------------------------------------------------------
    async def ensure_flee_helps_read(self) -> dict[str, Optional[str]]:
        helps: dict[str, Optional[str]] = {}
        for topic in ("wimpy", "flee"):
            body = self.db.get_help_topic_body(topic)
            if body is None and not self.gate.is_on_cooldown(f"combat:help:{topic}"):
                try:
                    res = await self.gate.send(
                        f"help {topic}", cooldown_key=f"combat:help:{topic}"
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

    async def configure_wimpy(self, wimpy_hp: int) -> bool:
        """Set MUD wimpy only after reading `help wimpy` and confirming `wimpy` command."""
        helps = await self.ensure_flee_helps_read()
        body = helps.get("wimpy") or ""
        if "wimpy" not in body.lower():
            return False
        try:
            res = await self.gate.send(
                f"wimpy {int(wimpy_hp)}", cooldown_key="combat:set_wimpy"
            )
            return res.outcome == "ok"
        except FailedActionError:
            return False

    def is_flee_direction_random(self, help_flee_body: Optional[str] = None) -> bool:
        body = help_flee_body if help_flee_body is not None else self.db.get_help_topic_body("flee")
        if not body:
            return False
        return "random" in body.lower()

    def is_flee_unsafe_here(self, room_key: Optional[str] = None) -> tuple[bool, Optional[str]]:
        if not self.is_flee_direction_random():
            return False, None
        st = self.db.get_character_state()
        r_key = room_key or st.get("room_key")
        if not r_key:
            return False, None
        if self.db.is_yigos_room(r_key):
            return True, "flee_random_in_yigos_room_near_ankheg"
        adj = self.db.is_room_adjacent_to_danger(r_key)
        if adj is not None:
            return True, f"flee_random_adjacent_to_danger:{adj.get('aggro_mob_name') or adj.get('danger_reason')}"
        return False, None

    # ------------------------------------------------------------------
    # Live Vitals, Prompts, Condition Lines, Damage, Mid-fight Arrivals
    # ------------------------------------------------------------------
    def _ensure_fight(
        self,
        mob_name: str,
        target_kw: Optional[str] = None,
        *,
        started_mid_fight: bool = False,
        identity_confirmed: bool = True,
    ) -> ActiveFightState:
        clean_in = str(mob_name or "").strip()
        if self.active_fight is not None:
            if self.active_fight.kill_seen:
                self._finalize_fight(
                    "victory",
                    notes=f"superseded_after_kill:{clean_in or 'next_mob'}",
                )
            else:
                if (
                    identity_confirmed
                    and not self.active_fight.identity_confirmed
                    and clean_in
                    and clean_in.lower() not in ("unknown mob", "mob")
                ):
                    self.active_fight.mob_name = clean_in
                    self.active_fight.target_keyword = target_kw or self._keyword_from_mob(clean_in)
                    self.active_fight.identity_confirmed = True
                return self.active_fight
        self.last_victory_info = None
        self._death_analyzed_this_fight = False
        self._recent_fight_lines = []
        st = self.db.get_character_state()
        gm = self.db.get_gear_metrics()
        bare = re.sub(r"^(?:a|an|the|some)\s+", "", clean_in, flags=re.IGNORECASE).strip()
        mob_row = (
            self.db.conn.execute(
                "SELECT mob_level, consider_text FROM mobs WHERE LOWER(name) IN (LOWER(?), LOWER(?)) LIMIT 1",
                (clean_in, bare),
            ).fetchone()
            if clean_in
            else None
        )
        now = self._clock()
        plvl_raw = st.get("level")
        php_raw = st.get("hp_max")
        hp_cur_raw = st.get("hp_cur")
        res_cur_raw = st.get("resource_cur")
        id_ok = bool(
            identity_confirmed
            and clean_in
            and clean_in.lower() not in ("unknown mob", "mob", "unknown", "target")
        )
        enc_uid = f"enc_{int(self._now_utc() * 1000)}_{uuid.uuid4().hex[:8]}"
        self.active_fight = ActiveFightState(
            mob_name=clean_in or "unknown mob",
            target_keyword=target_kw or self._keyword_from_mob(clean_in or "mob"),
            room_key=st.get("room_key"),
            room_vnum=st.get("room_vnum"),
            area=st.get("room_area"),
            start_ts=now,
            last_round_ts=now,
            enemies={clean_in} if clean_in else set(),
            resource_type=st.get("resource_type"),
            observation_source=self._active_observation_source or self.default_observation_source,
            player_level_snapshot=(int(plvl_raw) if (plvl_raw is not None and int(plvl_raw) > 0) else None),
            player_max_hp_snapshot=(int(php_raw) if (php_raw is not None and int(php_raw) > 0) else None),
            gear_score_snapshot=gm.get("gear_score"),
            weapon_type_snapshot=gm.get("weapon_type"),
            equipped_count_snapshot=gm.get("equipped_count"),
            mob_level_snapshot=(int(mob_row["mob_level"]) if (mob_row and mob_row["mob_level"] is not None) else None),
            consider_text_snapshot=(mob_row["consider_text"] if mob_row else None),
            duration_measurable=not started_mid_fight,
            identity_confirmed=id_ok,
            encounter_uid=enc_uid,
            round_start_hp=(int(hp_cur_raw) if hp_cur_raw is not None else None),
            round_start_hp_max=(int(php_raw) if (php_raw is not None and int(php_raw) > 0) else None),
            round_start_res=(int(res_cur_raw) if res_cur_raw is not None else None),
            round_start_res_type=str(st.get("resource_type")) if st.get("resource_type") else None,
            primary_mob_name=clean_in or "unknown mob",
        )
        hub = getattr(self, "integration", None)
        if hub is not None and hasattr(hub, "emit"):
            hub.emit(
                "combat_started",
                {
                    "mob_name": self.active_fight.mob_name,
                    "room_key": self.active_fight.room_key,
                    "area": self.active_fight.area,
                    "started_mid_fight": bool(started_mid_fight),
                },
                source="combat",
            )
        return self.active_fight

    @staticmethod
    def _add_enemy(fight: ActiveFightState, name: str) -> None:
        clean = name.strip()
        if not clean:
            return
        low = clean.lower()
        # Replace short keyword placeholder (e.g. 'eel') with full name (e.g. 'a big eel')
        to_remove = [
            e for e in fight.enemies
            if e.lower() != low and (e.lower() in low.split() or (fight.target_keyword and e.lower() == fight.target_keyword.lower() and e.lower() in low))
        ]
        for old in to_remove:
            fight.enemies.discard(old)
            if fight.mob_name == old:
                fight.mob_name = clean
        # Don't add short keyword if full name already tracked
        if any(low in e.lower().split() for e in fight.enemies if e.lower() != low):
            return
        fight.enemies.add(clean)

    @staticmethod
    def _keyword_from_mob(mob_name: str) -> str:
        from dod_bot_pkg.hunting import clean_mob_name_from_presence

        cleaned = clean_mob_name_from_presence(mob_name) or strip_ansi(mob_name).strip()
        tokens = [
            t.strip(".,!?:;'\"")
            for t in cleaned.lower().split()
            if t.strip(".,!?:;'\"") not in {"a", "an", "the", "some"}
        ]
        return tokens[-1] if tokens else "mob"

    def current_hp_pct(self) -> float:
        st = self.db.get_character_state()
        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        if hp_cur is None or not hp_max or int(hp_max) <= 0:
            return 1.0
        return max(0.0, float(hp_cur) / float(hp_max))

    def current_resource_pct(self) -> float:
        st = self.db.get_character_state()
        res_cur = st.get("resource_cur")
        res_max = st.get("resource_max")
        if res_cur is None or not res_max or int(res_max) <= 0:
            return 1.0
        return max(0.0, float(res_cur) / float(res_max))

    def enemy_count(self) -> int:
        if self.active_fight is None:
            return 0
        return max(1, len(self.active_fight.enemies))

    def _resolve_tactical_thresholds(
        self,
        *,
        mob_name: Optional[str] = None,
        area: Optional[str] = None,
    ) -> dict[str, Any]:
        if self.bosses is not None and hasattr(self.bosses, "_resolve_tactical_thresholds"):
            return self.bosses._resolve_tactical_thresholds(mob_name=mob_name, area=area)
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
        keys = ["global"]
        if area and str(area).strip():
            keys.append(f"area:{str(area).strip()}")
        if mob_name and str(mob_name).strip():
            keys.append(f"mob:{str(mob_name).strip()}")
        for sk in keys:
            ov = self.db.get_tactical_override(sk)
            if not ov:
                continue
            if ov.get("heal_hp_pct") is not None:
                heal_hp_pct = max(heal_hp_pct, float(ov["heal_hp_pct"]))
            if ov.get("flee_hp_pct") is not None:
                flee_hp_pct = max(flee_hp_pct, float(ov["flee_hp_pct"]))
            if ov.get("pre_buff_required"):
                pre_buff_required = True
        return {
            "heal_hp_pct": round(heal_hp_pct, 4),
            "flee_hp_pct": round(flee_hp_pct, 4),
            "rest_hp_mult": float(ad.get("rest_hp_mult") or 1.4),
            "preferred_style": ad.get("preferred_style"),
            "pre_buff_required": pre_buff_required,
            "require_full_hp_before_pull": False,
            "matched_scopes": list(ad.get("matched_scopes") or []),
        }

    def should_flee(self) -> tuple[bool, Optional[str]]:
        """Flee on dynamic burst-scaled life-or-death thresholds (flee costs XP)."""
        st = self.db.get_character_state()
        hp_cur = int(st.get("hp_cur") or 0)
        raw_hp_max = st.get("hp_max")
        hp_max: Optional[int] = (
            int(raw_hp_max)
            if (raw_hp_max is not None and int(raw_hp_max) > 0)
            else None
        )
        hp_pct: Optional[float] = self.current_hp_pct() if hp_max is not None else None

        mob_name = self.active_fight.mob_name if self.active_fight else None
        area = (self.active_fight.area if self.active_fight else None) or st.get("room_area")
        thresholds = self._resolve_tactical_thresholds(mob_name=mob_name, area=area)
        tuned_flee = float(thresholds.get("flee_hp_pct") or 0.35)

        flee_threshold = max(self.config.flee_hp_pct, tuned_flee)
        if self.bosses is not None:
            fight_burst = self.active_fight.max_burst if self.active_fight else 0
            hist_burst = 0
            if self.active_fight:
                ds = self.db.get_mob_danger_stats(self.active_fight.mob_name)
                if ds:
                    hist_burst = int(ds.get("max_burst") or 0)
            eff_burst = max(fight_burst, hist_burst)
            flee_threshold = max(
                self.config.flee_hp_pct,
                self.bosses.compute_dynamic_flee_hp_pct(eff_burst, hp_max),
                tuned_flee,
            )

            if self.active_fight and self.active_fight.rounds <= 2:
                scout_flee, scout_reason = self.bosses.check_early_combat_scout(
                    rounds=self.active_fight.rounds,
                    round_damages=self.active_fight.round_damages,
                    current_hp=hp_cur,
                )
                if scout_flee:
                    return True, scout_reason

        if (
            hp_max
            and self.active_fight
            and self.active_fight.round_damages
            and (self.config.flee_hp_pct >= 0.40 or self.bosses is not None)
            and any(d > 0.40 * hp_max for d in self.active_fight.round_damages)
        ):
            worst_burst = max(self.active_fight.round_damages)
            return True, f"single_round_burst_over_40pct:{worst_burst}/{hp_max}"

        if self.blood is not None and self.blood.uses_blood():
            fight_burst = self.active_fight.max_burst if self.active_fight else 0
            if self.active_fight:
                ds = self.db.get_mob_danger_stats(self.active_fight.mob_name)
                if ds:
                    fight_burst = max(fight_burst, int(ds.get("max_burst") or 0))
            avail = self.blood.get_available_blood_skills()
            c_skill = avail.get("combat")
            kw = self.active_fight.target_keyword if self.active_fight else "mob"
            has_refill = bool(c_skill and not self.gate.is_on_cooldown(f"blood:{c_skill}:{kw}"))
            b_flee, b_reason = self.blood.should_flee_low_bp_with_burst(
                fight_max_burst=fight_burst,
                has_combat_skill=has_refill,
            )
            if b_flee:
                return True, b_reason
        elif self.survival.uses_blood_points() and self.survival.is_bp_critical():
            return True, "critical_bp_buffer"

        enemies = self.enemy_count()
        if enemies >= self.config.outnumbered_threshold:
            return True, f"outnumbered:{enemies}>={self.config.outnumbered_threshold}"

        if hp_pct is not None:
            eff_round_worst = self.active_fight.round_worst if self.active_fight else 0
            eff_burst_now = max(
                eff_round_worst,
                self.active_fight.max_burst if self.active_fight else 0,
            )
            if self.active_fight:
                ds_now = self.db.get_mob_danger_stats(self.active_fight.mob_name)
                if ds_now:
                    eff_burst_now = max(eff_burst_now, int(ds_now.get("max_burst") or 0))
            in_add_phase = bool(self.active_fight and self.active_fight.add_phase)
            eff_flee_threshold = min(flee_threshold, 0.25) if in_add_phase and self.config.flee_hp_pct <= 0.40 else flee_threshold
            worst_mult = 3.0 if in_add_phase else 2.5
            burst_risk = bool(eff_round_worst > 0 and hp_cur <= worst_mult * eff_round_worst)
            if hp_pct < eff_flee_threshold or (burst_risk and hp_pct < 0.70):
                failed_flees = int(self.active_fight.failed_flees) if self.active_fight else 0
                opp_cond = (
                    (self.active_fight.last_condition if self.active_fight else None)
                    or st.get("opponent_condition")
                    or ""
                )
                if (
                    opp_cond
                    and _FOE_NEARLY_DEAD_RE.search(str(opp_cond))
                    and (
                        failed_flees > 0
                        or (hp_pct > 0.15 and (eff_burst_now == 0 or hp_cur > 1.5 * eff_burst_now))
                    )
                ):
                    return False, None
                reason_str = (
                    f"round_worst_burst:{hp_cur}<={worst_mult}*{eff_round_worst}"
                    if (burst_risk and hp_pct >= eff_flee_threshold)
                    else f"low_hp:{hp_pct:.2%}<{eff_flee_threshold:.0%}"
                )
                return True, reason_str

        if self._maul_flee_pending:
            return True, "mauled_quarantine_escape"

        return False, None

    def finalize_interrupted(self, reason: str = "interrupted") -> Optional[int]:
        """Finalize any open encounter on disconnect or #botstop without fabricating completion."""
        if self.active_fight is None:
            return None
        if self.active_fight.kill_seen:
            return self._finalize_fight("victory", notes=f"kill_seen_before:{reason}")
        return self._finalize_fight("interrupted", notes=reason)

    def _detect_special_attack(self, plain_line: str, fight: ActiveFightState) -> Optional[str]:
        if self.bosses is not None and hasattr(self.bosses, "detect_special_attack_line"):
            return self.bosses.detect_special_attack_line(
                plain_line,
                mob_name=fight.mob_name,
                mob_keyword=fight.target_keyword,
            )
        from dod_bot_pkg.bosses import BossEngine

        return BossEngine.detect_special_attack_line(
            plain_line,
            mob_name=fight.mob_name,
            mob_keyword=fight.target_keyword,
        )

    @staticmethod
    def _resolve_enemy_match(fight: ActiveFightState, candidate: Optional[str]) -> Optional[str]:
        if not candidate or str(candidate).strip().lower() in ("player", "you", "your"):
            return None
        cand_str = str(candidate).strip()
        cand_norm, is_part, _ = normalize_mob_identity(cand_str)
        if not is_part:
            for e in fight.enemies:
                e_norm, _, _ = normalize_mob_identity(e)
                if e_norm == cand_norm:
                    return e
            return cand_str
        return fight.mob_name if fight.identity_confirmed else cand_str

    def _record_fight_event(
        self,
        fight: ActiveFightState,
        evt: ParsedEvent,
        *,
        post_kill_override: Optional[bool] = None,
        actor_override: Optional[str] = None,
        extra_override: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        info = classify_combat_event(evt, in_combat=True)
        cat = str(info["category"])
        actor = actor_override or info.get("actor")
        target = info.get("target")
        extra = dict(extra_override or {})
        is_special = bool(extra.get("special_attack"))
        is_post_kill = fight.kill_seen if post_kill_override is None else bool(post_kill_override)

        attributed_mob: Optional[str] = None
        attr_conf = "certain"

        if cat == "player_damage_received" or is_special:
            mob_cand = self._resolve_enemy_match(fight, actor)
            if mob_cand is None and fight.identity_confirmed and len(fight.enemies) <= 1:
                mob_cand = fight.mob_name
                attr_conf = "probable"
            elif mob_cand is None:
                attr_conf = "ambiguous"
            else:
                attr_conf = "certain" if fight.identity_confirmed else "probable"
            attributed_mob = mob_cand
            if not is_post_kill:
                if mob_cand:
                    fight.round_attackers.add(mob_cand)
                fight.has_unflushed_incoming_before_kill = True
        elif cat in ("dodge", "parry", "block", "miss"):
            if actor and str(actor).strip().lower() != "player":
                mob_cand = self._resolve_enemy_match(fight, actor)
            else:
                mob_cand = self._resolve_enemy_match(fight, target)
            if mob_cand is None and fight.identity_confirmed and len(fight.enemies) <= 1:
                mob_cand = fight.mob_name
                attr_conf = "probable"
            elif mob_cand is None:
                attr_conf = "ambiguous"
            else:
                attr_conf = "certain" if fight.identity_confirmed else "probable"
            attributed_mob = mob_cand
            if mob_cand and not is_post_kill and str(actor or "").strip().lower() != "player":
                fight.round_attackers.add(mob_cand)
        elif cat in ("player_damage_dealt", "save_or_resist", "spell_or_skill_failure"):
            mob_cand = self._resolve_enemy_match(fight, target) or (
                self._resolve_enemy_match(fight, actor) if str(actor or "").lower() != "player" else None
            )
            if mob_cand is None and fight.identity_confirmed and len(fight.enemies) <= 1:
                mob_cand = fight.mob_name
                attr_conf = "probable"
            elif mob_cand is None:
                attr_conf = "ambiguous"
            else:
                attr_conf = "certain" if fight.identity_confirmed else "probable"
            attributed_mob = mob_cand
        elif cat == "healing":
            fight.healing_observed = True
            attributed_mob = None
            attr_conf = "certain"
        elif cat == "regeneration":
            fight.regen_observed = True
            attributed_mob = None
            attr_conf = "certain"
        elif cat == "dot_damage":
            fight.dot_observed = True
            attributed_mob = None
            attr_conf = "certain"
            if not is_post_kill:
                fight.has_unflushed_incoming_before_kill = True
        elif cat in ("affect_applied", "affect_removed"):
            attributed_mob = fight.mob_name if fight.identity_confirmed else None
            attr_conf = "probable"
        elif cat == "combat_termination":
            mob_cand = self._resolve_enemy_match(fight, target) or (
                fight.mob_name if fight.identity_confirmed else None
            )
            attributed_mob = mob_cand
            attr_conf = "certain" if mob_cand else "ambiguous"
        else:
            attributed_mob = None
            attr_conf = "ambiguous"

        if len(fight.enemies) >= 2:
            fight.multi_opponent_observed = True

        fight.event_seq += 1
        rec: dict[str, Any] = {
            "encounter_uid": fight.encounter_uid,
            "round_num": None if is_post_kill else fight.current_round_num,
            "post_kill_window": is_post_kill,
            "utc_epoch": self._now_utc(),
            "seq_in_fight": fight.event_seq,
            "category": cat,
            "event_kind": info["event_kind"],
            "actor": actor,
            "target": target,
            "attributed_mob": attributed_mob,
            "attribution_confidence": attr_conf,
            "attack": info.get("attack"),
            "verb": info.get("verb"),
            "severity_tier": info.get("severity_tier"),
            "amount": info.get("amount"),
            "amount_known": bool(info.get("amount_known")),
            "affect_name": info.get("affect_name"),
            "affect_polarity": info.get("affect_polarity"),
            "raw_ansi": evt.raw_ansi,
            "plain_text": evt.plain,
            "observation_source": fight.observation_source,
            "extra": extra,
        }
        fight.all_fight_events.append(rec)
        if is_post_kill:
            fight.post_kill_events.append(rec)
        else:
            fight.current_round_events.append(rec)
        return rec

    def _close_current_round(
        self,
        fight: ActiveFightState,
        *,
        prompt_data: dict[str, Any],
        hp_before: Optional[int],
        res_before: Optional[int],
        new_res: Optional[int],
        res_type: Optional[str],
        round_duration: float,
    ) -> dict[str, Any]:
        round_num = fight.current_round_num
        start_hp = hp_before if fight.round_start_hp is None else fight.round_start_hp
        hp_after = int(prompt_data["hp_cur"])
        hp_max_raw = prompt_data.get("hp_max")
        hp_max_val: Optional[int] = (
            int(hp_max_raw)
            if (hp_max_raw is not None and int(hp_max_raw) > 0)
            else fight.round_start_hp_max
        )
        hp_delta = (hp_after - int(start_hp)) if start_hp is not None else None
        hp_loss = max(0, int(start_hp) - hp_after) if start_hp is not None else 0
        hp_gain = max(0, hp_after - int(start_hp)) if start_hp is not None else 0

        start_res = res_before if fight.round_start_res is None else fight.round_start_res
        res_delta = (
            (int(new_res) - int(start_res))
            if (new_res is not None and start_res is not None)
            else None
        )

        evts = list(fight.current_round_events)
        incoming_evts = [
            e
            for e in evts
            if e["category"] == "player_damage_received"
            or bool((e.get("extra") or {}).get("special_attack"))
        ]
        outgoing_evts = [e for e in evts if e["category"] == "player_damage_dealt"]
        heal_evts = [e for e in evts if e["category"] == "healing"]
        regen_evts = [e for e in evts if e["category"] == "regeneration"]
        dot_evts = [e for e in evts if e["category"] == "dot_damage"]

        def _sum_explicit(items: list[dict[str, Any]]) -> Optional[int]:
            vals = [int(x["amount"]) for x in items if x.get("amount_known") and x.get("amount") is not None]
            return sum(vals) if vals else None

        explicit_incoming_vals = [
            int(x["amount"]) for x in incoming_evts if x.get("amount_known") and x.get("amount") is not None
        ]
        all_incoming_numeric = bool(incoming_evts) and len(explicit_incoming_vals) == len(incoming_evts)
        explicit_incoming_dmg = _sum_explicit(incoming_evts)
        explicit_outgoing_dmg = _sum_explicit(outgoing_evts)
        explicit_healing = _sum_explicit(heal_evts)
        explicit_regen = _sum_explicit(regen_evts)
        explicit_dot_dmg = _sum_explicit(dot_evts)

        opponents_by_norm: dict[str, str] = {}
        for att in fight.round_attackers:
            nm, partial, _ = normalize_mob_identity(att)
            if not partial and nm not in opponents_by_norm:
                opponents_by_norm[nm] = att
        for e in evts:
            if e["category"] in ("player_damage_received", "miss", "dodge", "parry", "block") or bool(
                (e.get("extra") or {}).get("special_attack")
            ):
                cand = e.get("attributed_mob") or (
                    e.get("actor") if str(e.get("actor") or "").lower() != "player" else e.get("target")
                )
                if cand:
                    nm, partial, _ = normalize_mob_identity(str(cand))
                    if not partial and nm not in opponents_by_norm:
                        opponents_by_norm[nm] = str(cand)

        active_enemy_norms = {
            normalize_mob_identity(e)[0]
            for e in fight.enemies
            if not normalize_mob_identity(e)[1]
        }
        multi_opp = len(opponents_by_norm) >= 2 or (len(active_enemy_norms) >= 2 and not all_incoming_numeric)
        if multi_opp:
            fight.multi_opponent_observed = True

        confound_reasons: list[str] = []
        if not fight.identity_confirmed:
            confound_reasons.append("ambiguous_mob_identity")
        if multi_opp:
            confound_reasons.append("multiple_opponents")
        heal_overlap = bool(heal_evts) and (bool(incoming_evts) or bool(dot_evts) or hp_loss > 0)
        if heal_overlap:
            confound_reasons.append("heal_present")
        regen_overlap = (bool(regen_evts) and (bool(incoming_evts) or bool(dot_evts) or hp_loss > 0)) or (
            hp_gain > 0 and not heal_evts and (bool(incoming_evts) or bool(dot_evts))
        )
        if regen_overlap:
            confound_reasons.append("regen_observed")
        if bool(dot_evts) and bool(incoming_evts):
            confound_reasons.append("dot_present")
        unexplained_drop = hp_loss > 0 and not incoming_evts and not dot_evts
        if unexplained_drop:
            confound_reasons.append("unexplained_hp_drop")

        # When every incoming hit in a 1-opponent round has explicit numeric text, heal/regen/DoT
        # do not require inferring damage from net HP delta.
        if (
            all_incoming_numeric
            and len(opponents_by_norm) <= 1
            and fight.identity_confirmed
            and not unexplained_drop
        ):
            confound_reasons = [
                r for r in confound_reasons if r not in ("heal_present", "regen_observed", "dot_present")
            ]

        confounded = bool(confound_reasons)
        clean_incoming_dmg: Optional[int] = None
        if not confounded:
            if all_incoming_numeric:
                clean_incoming_dmg = sum(explicit_incoming_vals)
                attr_conf = "certain"
            elif not incoming_evts:
                clean_incoming_dmg = 0
                attr_conf = "certain" if fight.identity_confirmed else "probable"
            elif start_hp is None:
                confounded = True
                confound_reasons.append("missing_hp_before")
                attr_conf = "ambiguous"
            else:
                clean_incoming_dmg = hp_loss
                attr_conf = "certain" if len(active_enemy_norms) <= 1 else "probable"
        else:
            attr_conf = "ambiguous"

        if not confounded and clean_incoming_dmg is not None:
            fight.clean_rounds_count += 1
            fight.clean_round_damages.append(int(clean_incoming_dmg))
            fight.clean_damage_taken += int(clean_incoming_dmg)
            if int(clean_incoming_dmg) > fight.clean_max_burst:
                fight.clean_max_burst = int(clean_incoming_dmg)
        else:
            fight.confounded_rounds_count += 1

        event_counts: dict[str, int] = {}
        for e in evts:
            c = str(e["category"])
            event_counts[c] = event_counts.get(c, 0) + 1

        round_actor: Optional[str] = None
        if len(opponents_by_norm) == 1:
            round_actor = next(iter(opponents_by_norm.values()))
        elif len(opponents_by_norm) > 1:
            round_actor = None
        elif incoming_evts or outgoing_evts:
            round_actor = fight.mob_name if fight.identity_confirmed else None

        rec = {
            "encounter_uid": fight.encounter_uid,
            "round_num": round_num,
            "utc_epoch": self._now_utc(),
            "mob_name": fight.mob_name,
            "actor": round_actor,
            "attribution_confidence": attr_conf,
            "round_start_hp": int(start_hp) if start_hp is not None else None,
            "round_end_hp": hp_after,
            "hp_max": hp_max_val,
            "hp_delta": hp_delta,
            "round_start_res": int(start_res) if start_res is not None else None,
            "round_end_res": int(new_res) if new_res is not None else None,
            "res_type": res_type,
            "res_delta": res_delta,
            "explicit_incoming_dmg": explicit_incoming_dmg,
            "explicit_outgoing_dmg": explicit_outgoing_dmg,
            "explicit_healing": explicit_healing,
            "explicit_regen": explicit_regen,
            "explicit_dot_dmg": explicit_dot_dmg,
            "clean_incoming_dmg": clean_incoming_dmg,
            "confounded": confounded,
            "confound_reasons": confound_reasons,
            "event_counts": event_counts,
            "opponents": list(opponents_by_norm.values()),
            "duration_sec": round_duration,
            "observation_source": fight.observation_source,
        }
        fight.round_records.append(rec)

        self._record_damage_verb_round_observations(
            fight,
            round_rec=rec,
            evts=evts,
            incoming_evts=incoming_evts,
            start_hp=start_hp,
            hp_after=hp_after,
            hp_max_val=hp_max_val,
            hp_loss=hp_loss,
            confounded=confounded,
            confound_reasons=confound_reasons,
        )

        fight.current_round_num += 1
        fight.current_round_events = []
        fight.round_attackers.clear()
        fight.has_unflushed_incoming_before_kill = False
        fight.flee_attempted = False
        fight.round_start_hp = hp_after
        fight.round_start_hp_max = hp_max_val
        fight.round_start_res = int(new_res) if new_res is not None else start_res
        if res_type:
            fight.round_start_res_type = res_type
        return rec

    def _record_damage_verb_round_observations(
        self,
        fight: ActiveFightState,
        *,
        round_rec: Optional[dict[str, Any]],
        evts: list[dict[str, Any]],
        incoming_evts: list[dict[str, Any]],
        start_hp: Optional[int],
        hp_after: Optional[int],
        hp_max_val: Optional[int],
        hp_loss: int,
        confounded: bool,
        confound_reasons: list[str],
        missing_prompt: bool = False,
        commit: bool = True,
    ) -> None:
        """Persist raw damage-verb observations; only attribute round HP delta cleanly without splitting hits."""
        if not hasattr(self.db, "record_damage_verb_observation"):
            return
        st_now = self.db.get_character_state()
        p_lvl = fight.player_level_snapshot or st_now.get("level")
        p_cls = st_now.get("class_name")
        p_armor = st_now.get("armor")
        w_type = fight.weapon_type_snapshot
        rnum = int(round_rec["round_num"]) if round_rec and round_rec.get("round_num") is not None else fight.current_round_num
        flee_in_round = bool(fight.flee_attempted) or any(
            e.get("event_kind") in ("combat_flee", "combat_flee_xp") for e in evts
        )

        for ev in evts:
            cat = str(ev.get("category") or "")
            if cat not in ("player_damage_received", "player_damage_dealt"):
                continue
            verb_txt = str(ev.get("verb") or "").strip()
            if not verb_txt:
                continue
            direction = "incoming" if cat == "player_damage_received" else "outgoing"
            mob_nm = (
                ev.get("attributed_mob")
                or (ev.get("actor") if direction == "incoming" else ev.get("target"))
                or fight.mob_name
            )
            mob_lvl = fight.mob_level_snapshot
            if mob_lvl is None and mob_nm and hasattr(self.db, "get_mob"):
                mrow = self.db.get_mob(str(mob_nm))
                if mrow and mrow.get("mob_level") is not None:
                    mob_lvl = int(mrow["mob_level"])

            exp_amt = int(ev["amount"]) if (ev.get("amount_known") and ev.get("amount") is not None) else None
            if exp_amt is not None:
                attributable = True
                attr_dmg: Optional[int] = exp_amt
                attr_src = "explicit_number"
                ev_conf = False
                ev_conf_reason = None
            elif direction == "incoming":
                reasons = list(confound_reasons)
                if missing_prompt:
                    reasons.append("missing_closing_prompt")
                if len(incoming_evts) > 1 and "multi_hit_round" not in reasons:
                    reasons.append("multi_hit_round")
                if start_hp is None and "missing_hp_before" not in reasons:
                    reasons.append("missing_hp_before")
                if hp_after is None:
                    reasons.append("missing_hp_after")
                elif int(hp_after) <= 0:
                    reasons.append("player_death_hp_cap")
                if flee_in_round:
                    reasons.append("flee_in_round")
                if confounded or reasons:
                    attributable = False
                    attr_dmg = None
                    attr_src = "confounded"
                    ev_conf = True
                    ev_conf_reason = ";".join(dict.fromkeys(reasons)) if reasons else "confounded_round"
                else:
                    attributable = True
                    attr_dmg = int(hp_loss)
                    attr_src = "unconfounded_round_delta"
                    ev_conf = False
                    ev_conf_reason = None
            else:
                attributable = False
                attr_dmg = None
                attr_src = "unmeasured_outgoing"
                ev_conf = False
                ev_conf_reason = "no_explicit_damage_number"

            self.db.record_damage_verb_observation(
                encounter_uid=fight.encounter_uid,
                round_num=rnum,
                utc_epoch=ev.get("utc_epoch"),
                direction=direction,
                raw_line=str(ev.get("raw_ansi") or ev.get("plain_text") or ""),
                plain_text=str(ev.get("plain_text") or ""),
                verb=verb_txt,
                attack=ev.get("attack"),
                severity_tier=ev.get("severity_tier"),
                explicit_amount=exp_amt,
                attributed_hp_loss=attr_dmg,
                hp_before=int(start_hp) if start_hp is not None else None,
                hp_after=int(hp_after) if hp_after is not None else None,
                hp_max=int(hp_max_val) if hp_max_val is not None else None,
                attributable=attributable,
                attribution_source=attr_src,
                confounded=ev_conf,
                confound_reason=ev_conf_reason,
                mob_name=str(mob_nm) if mob_nm else None,
                mob_level=mob_lvl,
                player_level=int(p_lvl) if p_lvl is not None else None,
                player_class=str(p_cls) if p_cls else None,
                armor=int(p_armor) if p_armor is not None else None,
                weapon_type=str(w_type) if w_type else None,
                provenance=str(fight.observation_source or "live"),
                commit=commit,
            )

    def _finalize_fight(self, result: str, notes: Optional[str] = None) -> Optional[int]:
        fight = self.active_fight
        if fight is None:
            return None
        if fight.current_round_events:
            inc_unclosed = [
                e for e in fight.current_round_events
                if e.get("category") == "player_damage_received"
                or bool((e.get("extra") or {}).get("special_attack"))
            ]
            self._record_damage_verb_round_observations(
                fight,
                round_rec=None,
                evts=list(fight.current_round_events),
                incoming_evts=inc_unclosed,
                start_hp=fight.round_start_hp,
                hp_after=None,
                hp_max_val=fight.round_start_hp_max,
                hp_loss=0,
                confounded=True,
                confound_reasons=["missing_closing_prompt"],
                missing_prompt=True,
                commit=False,
            )
        elapsed = max(0.0, self._clock() - fight.start_ts)
        dur_val = elapsed if (fight.duration_measurable and elapsed > 0.0) else None
        dmg_observed = fight.hp_samples_observed > 0 and fight.rounds > 0
        rds_val = fight.rounds if fight.rounds > 0 else None
        dmg_val = fight.damage_taken if dmg_observed else None
        burst_val = fight.max_burst if dmg_observed else None
        dpr_val = (
            round(float(fight.damage_taken) / float(fight.rounds), 3)
            if (dmg_observed and fight.rounds > 0)
            else None
        )
        rdmg_val = list(fight.round_damages) if dmg_observed else None
        xp_val = fight.xp_gained if (result == "victory" and fight.xp_observed) else None

        has_substantive_clean_round = any(
            (not rr.get("confounded"))
            and rr.get("clean_incoming_dmg") is not None
            and (
                int(rr.get("clean_incoming_dmg") or 0) > 0
                or int((rr.get("event_counts") or {}).get("player_damage_received") or 0) > 0
                or int((rr.get("event_counts") or {}).get("miss") or 0) > 0
                or int((rr.get("event_counts") or {}).get("dodge") or 0) > 0
                or int((rr.get("event_counts") or {}).get("parry") or 0) > 0
                or int((rr.get("event_counts") or {}).get("block") or 0) > 0
            )
            for rr in fight.round_records
        )

        if fight.rounds <= 0 or (fight.clean_rounds_count == 0 and fight.confounded_rounds_count == 0):
            meas_conf = "unmeasured"
            clean_dmg_val: Optional[int] = None
            clean_burst_val: Optional[int] = None
            clean_dpr_val: Optional[float] = None
            clean_rdmg_val: Optional[list[int]] = None
        elif fight.clean_rounds_count > 0 and fight.confounded_rounds_count == 0:
            meas_conf = "clean"
            clean_dmg_val = fight.clean_damage_taken
            clean_burst_val = fight.clean_max_burst
            clean_dpr_val = round(float(fight.clean_damage_taken) / float(fight.clean_rounds_count), 3)
            clean_rdmg_val = list(fight.clean_round_damages)
        elif fight.clean_rounds_count > 0 and has_substantive_clean_round:
            meas_conf = "partial"
            clean_dmg_val = fight.clean_damage_taken
            clean_burst_val = fight.clean_max_burst
            clean_dpr_val = round(float(fight.clean_damage_taken) / float(fight.clean_rounds_count), 3)
            clean_rdmg_val = list(fight.clean_round_damages)
        else:
            meas_conf = "confounded"
            clean_dmg_val = None
            clean_burst_val = None
            clean_dpr_val = None
            clean_rdmg_val = None

        cat_counts: dict[str, int] = {}
        confound_tally: dict[str, int] = {}
        unknown_count = 0
        for ev in fight.all_fight_events:
            c = str(ev["category"])
            cat_counts[c] = cat_counts.get(c, 0) + 1
            if c == "unknown":
                unknown_count += 1
        for rr in fight.round_records:
            for cr in rr.get("confound_reasons") or []:
                confound_tally[cr] = confound_tally.get(cr, 0) + 1
        attr_summary = {
            "category_counts": cat_counts,
            "confound_reasons": confound_tally,
            "unknown_events": unknown_count,
            "post_kill_events": len(fight.post_kill_events),
        }

        enc_id = self.db.record_mob_encounter(
            mob_name=fight.mob_name,
            outcome=result,
            utc_epoch=self._now_utc(),
            observation_source=fight.observation_source,
            player_level=fight.player_level_snapshot,
            player_max_hp=fight.player_max_hp_snapshot,
            gear_score=fight.gear_score_snapshot,
            weapon_type=fight.weapon_type_snapshot,
            equipped_count=fight.equipped_count_snapshot,
            duration_sec=dur_val,
            rounds=rds_val,
            xp_gained=xp_val,
            damage_taken=dmg_val,
            max_burst=burst_val,
            avg_dpr=dpr_val,
            round_damages=rdmg_val,
            special_attacks=fight.special_attacks,
            mob_level=fight.mob_level_snapshot,
            consider_text=fight.consider_text_snapshot,
            room_key=fight.room_key,
            room_vnum=fight.room_vnum,
            area=fight.area,
            notes=notes,
            is_partial_identity=(not fight.identity_confirmed),
            encounter_uid=fight.encounter_uid,
            clean_damage_taken=clean_dmg_val,
            clean_max_burst=clean_burst_val,
            clean_avg_dpr=clean_dpr_val,
            clean_round_damages=clean_rdmg_val,
            clean_rounds_count=fight.clean_rounds_count,
            confounded_rounds_count=fight.confounded_rounds_count,
            healing_observed=fight.healing_observed,
            regen_observed=fight.regen_observed,
            dot_damage_observed=fight.dot_observed,
            multi_opponent_observed=fight.multi_opponent_observed,
            measurement_confidence=meas_conf,
            attribution_summary=attr_summary,
            commit=False,
        )

        round_id_map: dict[int, int] = {}
        for rr in fight.round_records:
            rid = self.db.record_combat_round(
                encounter_id=enc_id,
                encounter_uid=fight.encounter_uid,
                round_num=int(rr["round_num"]),
                utc_epoch=rr["utc_epoch"],
                mob_name=rr["mob_name"],
                actor=rr["actor"],
                attribution_confidence=rr["attribution_confidence"],
                round_start_hp=rr["round_start_hp"],
                round_end_hp=rr["round_end_hp"],
                hp_max=rr["hp_max"],
                hp_delta=rr["hp_delta"],
                round_start_res=rr["round_start_res"],
                round_end_res=rr["round_end_res"],
                res_type=rr["res_type"],
                res_delta=rr["res_delta"],
                explicit_incoming_dmg=rr["explicit_incoming_dmg"],
                explicit_outgoing_dmg=rr["explicit_outgoing_dmg"],
                explicit_healing=rr["explicit_healing"],
                explicit_regen=rr["explicit_regen"],
                explicit_dot_dmg=rr["explicit_dot_dmg"],
                clean_incoming_dmg=rr["clean_incoming_dmg"],
                confounded=bool(rr["confounded"]),
                confound_reasons=rr["confound_reasons"],
                event_counts=rr["event_counts"],
                opponents=rr["opponents"],
                duration_sec=rr["duration_sec"],
                observation_source=rr["observation_source"],
                commit=False,
            )
            round_id_map[int(rr["round_num"])] = rid

        for ev in fight.all_fight_events:
            is_pk = bool(ev.get("post_kill_window"))
            rnum = ev.get("round_num")
            rid_link = round_id_map.get(int(rnum)) if (not is_pk and rnum is not None) else None
            self.db.record_combat_round_event(
                encounter_id=enc_id,
                encounter_uid=fight.encounter_uid,
                round_id=rid_link,
                round_num=int(rnum) if (not is_pk and rnum is not None) else None,
                post_kill_window=is_pk,
                utc_epoch=ev["utc_epoch"],
                seq_in_fight=int(ev["seq_in_fight"]),
                category=ev["category"],
                event_kind=ev["event_kind"],
                actor=ev["actor"],
                target=ev["target"],
                attributed_mob=ev["attributed_mob"],
                attribution_confidence=ev["attribution_confidence"],
                attack=ev["attack"],
                verb=ev["verb"],
                severity_tier=ev["severity_tier"],
                amount=ev["amount"],
                amount_known=bool(ev["amount_known"]),
                affect_name=ev["affect_name"],
                affect_polarity=ev["affect_polarity"],
                raw_ansi=ev["raw_ansi"],
                plain_text=ev["plain_text"],
                observation_source=ev["observation_source"],
                extra=ev.get("extra"),
                commit=False,
            )

        norm_m, _, _ = normalize_mob_identity(fight.mob_name)
        self._last_finalized_encounter = {
            "encounter_id": enc_id,
            "encounter_uid": fight.encounter_uid,
            "mob_name": fight.mob_name,
            "norm_mob": norm_m,
            "seq": fight.event_seq,
            "source": fight.observation_source,
        }

        row_id = self.db.insert_combat_log(
            mob_name=fight.mob_name,
            room_key=fight.room_key,
            room_vnum=fight.room_vnum,
            area=fight.area,
            actions=fight.actions,
            damage_dealt_events=fight.damage_dealt_events,
            damage_taken=fight.damage_taken,
            resource_type=fight.resource_type,
            resource_used=fight.resource_used,
            resource_gained=fight.resource_gained,
            time_to_kill_sec=elapsed,
            rounds=fight.rounds,
            xp_gained=fight.xp_gained,
            result=result,
            notes=notes,
        )
        if self.bosses is not None:
            self.bosses.record_fight_outcome(
                mob_name=fight.mob_name,
                outcome=result,
                room_key=fight.room_key,
                room_vnum=fight.room_vnum,
                area=fight.area,
                round_damages=fight.round_damages,
                special_attacks=fight.special_attacks,
                rounds=fight.rounds,
                loot=fight.loot_items,
                notes=notes,
            )
        if self.knowledge is not None and fight.mob_name:
            try:
                self.knowledge.record_mob_encounter_observation(
                    fight.mob_name,
                    outcome=result,
                    max_burst=clean_burst_val if clean_burst_val is not None else burst_val,
                    avg_dpr=clean_dpr_val if clean_dpr_val is not None else dpr_val,
                    xp_gained=xp_val,
                    consider_text=fight.consider_text_snapshot,
                    player_level=fight.player_level_snapshot,
                    player_max_hp=fight.player_max_hp_snapshot,
                    gear_score=fight.gear_score_snapshot,
                    duration_sec=dur_val,
                    room_key=fight.room_key,
                    area=fight.area,
                )
            except Exception:
                pass
        if result in ("fled", "recalled") and fight.mob_name and hasattr(self.db, "record_mob_flee_avoid"):
            lvl_snap = fight.player_level_snapshot or self.db.get_character_state().get("level") or 1
            self.db.record_mob_flee_avoid(fight.mob_name, int(lvl_snap))
        if fight.mob_name and hasattr(self.db, "update_mob_combat_history"):
            w_d = 1 if result == "victory" else 0
            f_d = 1 if result in ("fled", "recalled") else 0
            d_d = 1 if result == "death" else 0
            eff_kl = None
            if self.bosses is not None and hasattr(self.bosses, "compute_effective_mob_kill_level"):
                try:
                    eff_kl = self.bosses.compute_effective_mob_kill_level(fight.mob_name)
                except Exception:
                    eff_kl = None
            self.db.update_mob_combat_history(
                fight.mob_name,
                wins_delta=w_d,
                flees_delta=f_d,
                deaths_delta=d_d,
                kill_level=eff_kl,
                now_utc=self._now_utc(),
            )
        self._maul_flee_pending = False
        self.active_fight = None
        if result == "victory":
            combined_loot: list[dict[str, Any]] = []
            seen_names: set[str] = set()
            for n in fight.loot_items:
                low_n = n.strip().lower()
                if low_n and low_n not in seen_names:
                    seen_names.add(low_n)
                    combined_loot.append({"name": n, "in_inventory": True})
            for n in fight.corpse_items:
                low_n = n.strip().lower()
                if low_n and low_n not in seen_names:
                    seen_names.add(low_n)
                    combined_loot.append({"name": n, "in_inventory": False})
            self.last_victory_info = {
                "mob_name": fight.mob_name,
                "room_key": fight.room_key,
                "loot_items": combined_loot,
            }
            if fight.mob_name and fight.room_key and hasattr(self.db, "record_mob_absent_or_killed"):
                try:
                    self.db.record_mob_absent_or_killed(
                        fight.mob_name,
                        fight.room_key,
                        reason="killed",
                        area=fight.area,
                        now_utc=self._now_utc(),
                    )
                except Exception:
                    pass
            self.db.record_perf_metric(
                "kill",
                elapsed,
                area=fight.area,
                target=fight.mob_name,
                command=fight.last_action_cmd,
                detail={"xp": xp_val, "rounds": rds_val},
            )
        try:
            self.catalogue.flush_pending_kill()
        except Exception:
            pass
        summary_payload = {
            "mob_name": fight.mob_name,
            "actions": list(fight.actions),
            "damage_dealt_events": fight.damage_dealt_events,
            "damage_taken": fight.damage_taken,
            "resource_used": fight.resource_used,
            "time_to_kill_sec": elapsed,
            "xp_gained": fight.xp_gained,
            "result": result,
            "xp_penalty_detected": (
                self.detect_xp_penalty(fight.mob_name, xp_val)[0]
                if (result == "victory" and xp_val is not None and xp_val > 0)
                else False
            ),
            "max_burst": fight.max_burst,
            "clean_max_burst": clean_burst_val,
            "measurement_confidence": meas_conf,
            "special_attacks": list(fight.special_attacks),
            "room_key": fight.room_key,
            "area": fight.area,
        }
        if self.on_fight_finished is not None:
            self.on_fight_finished(summary_payload)
        else:
            hub = getattr(self, "integration", None)
            if hub is not None and hasattr(hub, "emit"):
                hub.emit("fight_finished", summary_payload, source="combat")
        return row_id

    def _remove_expired_buff(self, effect_hint: str) -> list[str]:
        clean_hint = re.sub(r"^(?:a|an|the|your)\s+", "", effect_hint.strip().lower()).strip(" .!")
        if not clean_hint:
            return []
        hint_tokens = {t for t in re.split(r"[^a-z0-9]+", clean_hint) if len(t) >= 3}
        buffs = list(self.db.get_kv("active_buffs", []) or [])
        if not buffs:
            return []
        kept: list[Any] = []
        removed: list[str] = []
        for b in buffs:
            b_str = str(b)
            b_low = b_str.strip().lower()
            b_tokens = {t for t in re.split(r"[^a-z0-9]+", b_low) if len(t) >= 3}
            if clean_hint in b_low or b_low in clean_hint or (hint_tokens and b_tokens and bool(hint_tokens & b_tokens)):
                removed.append(b_str)
            else:
                kept.append(b)
        if removed:
            self.db.set_kv("active_buffs", kept)
        return removed

    def _record_debuff(self, debuff: str) -> None:
        debuffs = list(self.db.get_kv("active_debuffs", []) or [])
        if debuff not in debuffs:
            debuffs.append(debuff)
            self.db.set_kv("active_debuffs", debuffs)

    def _clear_debuff(self, debuff: str) -> None:
        debuffs = list(self.db.get_kv("active_debuffs", []) or [])
        if debuff in debuffs:
            debuffs = [d for d in debuffs if d != debuff]
            self.db.set_kv("active_debuffs", debuffs)

    def _track_affect_duration(
        self,
        phase: str,
        affect_name: str,
        *,
        polarity: str = "buff",
    ) -> Optional[float]:
        norm = re.sub(r"^(?:a|an|the|your)\s+", "", str(affect_name or "").strip().lower()).strip(" .!")
        if not norm:
            return None
        now_utc = self._now_utc()
        ts_map = dict(self.db.get_kv("active_affect_timestamps", {}) or {})
        if phase == "applied":
            ts_map[norm] = {"started_utc": float(now_utc), "polarity": str(polarity or "buff")}
            self.db.set_kv("active_affect_timestamps", ts_map)
            return None
        if phase == "removed":
            entry = None
            matched_key = None
            if norm in ts_map:
                matched_key = norm
                entry = ts_map.get(norm)
            else:
                norm_toks = {t for t in re.split(r"[^a-z0-9]+", norm) if len(t) >= 3}
                for k, v in ts_map.items():
                    k_toks = {t for t in re.split(r"[^a-z0-9]+", str(k)) if len(t) >= 3}
                    if norm in str(k) or str(k) in norm or (norm_toks and k_toks and bool(norm_toks & k_toks)):
                        matched_key = str(k)
                        entry = v
                        break
            if matched_key is None or not isinstance(entry, dict):
                return None
            ts_map.pop(matched_key, None)
            self.db.set_kv("active_affect_timestamps", ts_map)
            started = valid_utc_epoch(entry.get("started_utc"))
            if started is None:
                return None
            dur = round(max(0.0, float(now_utc) - float(started)), 3)
            if self.world_intel is not None and hasattr(self.world_intel, "record_affect_duration_sample"):
                try:
                    st = self.db.get_character_state()
                    self.world_intel.record_affect_duration_sample(
                        matched_key,
                        dur,
                        polarity=str(entry.get("polarity") or polarity or "buff"),
                        char_level=st.get("level"),
                        char_class=st.get("class_name"),
                    )
                except Exception:
                    pass
            return dur
        return None

    def _inspect_buff_and_debuff_line(self, plain_line: str) -> Optional[dict[str, Any]]:
        clean = plain_line.strip()
        if not clean:
            return None
        low_clean = clean.lower()
        if "rigorous warm-up" in low_clean:
            self.db.set_kv("skills:warmup_active", True)
            self.db.set_kv("skills:warmup_off", False)
        if "muscles have cooled down" in low_clean:
            removed = self._remove_expired_buff("warmup")
            dur = self._track_affect_duration("removed", removed[0] if removed else "warmup", polarity="buff")
            self.db.set_kv("skills:warmup_active", False)
            self.db.set_kv("skills:warmup_off", True)
            self.db.set_kv("skills:warmup_max_hp", None)
            self.db.set_kv("skills:warmup_cooldown_until_utc", None)
            if self.gate is not None and hasattr(self.gate, "clear_cooldown"):
                try:
                    self.gate.clear_cooldown("skills:warmup")
                except Exception:
                    pass
            return {"kind": "buff_expired", "hint": "warmup", "removed": removed or ["warmup"], "duration_sec": dur}
        m_wear = _BUFF_WEAR_OFF_RE.match(clean)
        if m_wear:
            hint = (m_wear.group(1) or m_wear.group(2) or "").strip()
            removed = self._remove_expired_buff(hint)
            dur = self._track_affect_duration("removed", removed[0] if removed else hint, polarity="buff")
            return {"kind": "buff_expired", "hint": hint, "removed": removed, "duration_sec": dur}
        for debuff_name, pat in _DEBUFF_CURED_PATTERNS:
            if pat.search(clean):
                self._clear_debuff(debuff_name)
                dur = self._track_affect_duration("removed", debuff_name, polarity="debuff")
                return {"kind": "debuff_cured", "debuff": debuff_name, "duration_sec": dur}
        for debuff_name, pat in _DEBUFF_PATTERNS:
            if pat.search(clean):
                self._record_debuff(debuff_name)
                self._track_affect_duration("applied", debuff_name, polarity="debuff")
                return {"kind": "debuff_applied", "debuff": debuff_name}
        return None

    @staticmethod
    def _extract_action_name(cmd: Optional[str]) -> str:
        c = (cmd or "").strip().lower()
        m = re.match(r"cast\s+'([^']+)'", c)
        if m:
            return m.group(1).strip()
        m2 = re.match(r"cast\s+(\S+)", c)
        if m2:
            return m2.group(1).strip()
        return c.split()[0] if c else ""

    def _inspect_durability_line(self, plain_line: str) -> Optional[dict[str, Any]]:
        if self.equipment is not None and hasattr(self.equipment, "detect_durability_warning"):
            hit = self.equipment.detect_durability_warning(plain_line, context="combat")
            if hit:
                return {"kind": "gear_durability", **hit}
            return None
        from dod_bot_pkg.equipment import is_gear_durability_warning

        warn = is_gear_durability_warning(plain_line, context="combat")
        if warn:
            self.db.set_kv("repair_needed", True)
            self.db.set_kv("last_durability_warning", plain_line.strip())
            return {"kind": "gear_durability", "repair_needed": True, "warning": warn, "line": plain_line.strip()}
        return None

    def _inspect_mob_immunity_line(self, plain_line: str) -> Optional[dict[str, Any]]:
        clean = plain_line.strip()
        if not clean:
            return None
        mob_name: Optional[str] = None
        what: Optional[str] = None
        eff_type: str = "immune"

        for eff, pat, reversed_groups in _MOB_IMMUNITY_PATTERNS:
            m = pat.match(clean)
            if m:
                if reversed_groups:
                    what = m.group(1).strip()
                    mob_name = m.group(2).strip()
                else:
                    mob_name = m.group(1).strip()
                    what = m.group(2).strip()
                eff_type = eff
                break

        if mob_name is None:
            m_gen = _MOB_GENERIC_UNAFFECTED_RE.match(clean)
            if m_gen:
                mob_name = m_gen.group(1).strip()
                eff_type = "unaffected"
                ref_cmd = self._last_dispatched_cmd or (
                    self.active_fight.last_action_cmd if self.active_fight else None
                )
                if ref_cmd:
                    what = self._extract_action_name(ref_cmd)

        if not mob_name or not what:
            return None
        # Ignore self-referential status lines unless clearly naming a mob
        if mob_name.lower() in ("you", "your"):
            return None

        what_clean = re.sub(r"\s+(?:spell|attack|damage)$", "", what.strip(), flags=re.IGNORECASE).strip(".'\"! ")
        if not what_clean:
            what_clean = what.strip(".'\"! ")

        target_mob_key = mob_name
        if self.active_fight and self.active_fight.mob_name:
            if (
                self.active_fight.mob_name.lower() in mob_name.lower()
                or mob_name.lower() in self.active_fight.mob_name.lower()
            ):
                target_mob_key = self.active_fight.mob_name

        self.db.record_mob_immunity(
            target_mob_key,
            what_clean,
            effect_type=eff_type,
            raw_line=clean,
        )
        if target_mob_key != mob_name:
            self.db.record_mob_immunity(
                mob_name,
                what_clean,
                effect_type=eff_type,
                raw_line=clean,
            )
        if self.knowledge is not None:
            try:
                self.knowledge.record_spell_or_skill_observation(
                    target_mob_key,
                    what_clean,
                    eff_type,
                    raw_line=clean,
                )
            except Exception:
                pass

        ref_cmd_fail = self._last_dispatched_cmd or (
            self.active_fight.last_action_cmd if self.active_fight else None
        )
        if self.active_fight is not None and ref_cmd_fail:
            act_name = self._extract_action_name(ref_cmd_fail)
            if act_name:
                cd_key = "combat:action:" + re.sub(r"\s+", "_", act_name)
                if self.db.is_mob_immune_to(
                    target_mob_key,
                    act_name,
                    help_body=self.db.get_help_topic_body(act_name),
                ):
                    self.active_fight.failed_actions.add(cd_key)

        return {
            "kind": "mob_immunity",
            "mob_name": target_mob_key,
            "damage_or_spell": what_clean,
            "effect_type": eff_type,
        }

    def _handle_death_side_effects(
        self,
        *,
        notes: str,
        st_snapshot: dict[str, Any],
        fight_snapshot: Optional[ActiveFightState],
    ) -> Optional[dict[str, Any]]:
        self.db.set_kv("active_buffs", [])
        self.db.set_kv("active_debuffs", [])
        self.db.set_kv("sleep_blocked_by_fever", False)
        self.db.set_kv("sleep_blocked_by_fever_until", None)
        death_area = (fight_snapshot.area if fight_snapshot else None) or st_snapshot.get("room_area")
        if self.area_readiness is not None and death_area and hasattr(self.area_readiness, "auto_avoid_area_if_needed"):
            try:
                self.area_readiness.auto_avoid_area_if_needed(
                    str(death_area),
                    reason=f"death:{fight_snapshot.mob_name if fight_snapshot else notes}",
                )
            except Exception:
                pass
        if self.run_analyzer is None or self._death_analyzed_this_fight:
            return None
        self._death_analyzed_this_fight = True
        st_now = self.db.get_character_state()
        uses_bp = self.survival.uses_blood_points()
        bp_val = st_now.get("resource_cur") if uses_bp else None
        if bp_val is None and uses_bp:
            bp_val = st_snapshot.get("resource_cur")
        return self.run_analyzer.analyze_death(
            mob_name=fight_snapshot.mob_name if fight_snapshot else None,
            room_key=(fight_snapshot.room_key if fight_snapshot else None) or st_snapshot.get("room_key"),
            room_vnum=(fight_snapshot.room_vnum if fight_snapshot else None) or st_snapshot.get("room_vnum"),
            area=death_area,
            hp_before=st_snapshot.get("hp_cur"),
            hp_max=st_snapshot.get("hp_max"),
            observed_burst=fight_snapshot.max_burst if fight_snapshot else None,
            bp_at_death=bp_val,
            enemy_count=max(1, len(fight_snapshot.enemies)) if fight_snapshot else 1,
            recent_lines=list(self._recent_fight_lines[-30:]),
            rounds=fight_snapshot.rounds if fight_snapshot else None,
            actions_taken=list(fight_snapshot.actions) if fight_snapshot else None,
            notes=notes,
        )

    def feed_line(
        self,
        raw_ansi: str,
        is_prompt_hint: bool = False,
        *,
        suppress_unknown_log: bool = False,
    ) -> list[dict[str, Any]]:
        """Process one incoming line (replay or live) cleanly, returning event summaries."""
        clean = strip_ansi(raw_ansi).strip()
        if not clean:
            return []
        if not is_prompt_hint and self.consume_streamed_line(raw_ansi):
            return self.inspect_line_events(raw_ansi, is_prompt_hint=False)

        self._recent_fight_lines.append(clean)
        if len(self._recent_fight_lines) > 50:
            self._recent_fight_lines = self._recent_fight_lines[-50:]

        self.gate.inspect_incoming_line(clean)
        events = self.parser.feed_line(raw_ansi, is_prompt_hint=is_prompt_hint)
        emitted: list[dict[str, Any]] = []
        st_before = self.db.get_character_state()
        prev_hp = st_before.get("hp_cur")
        prev_res = st_before.get("resource_cur")
        char_class = st_before.get("class_name")

        for evt in events:
            self.db.log_raw_line(raw_ansi, evt.plain, is_prompt_hint, evt.kind)

            if evt.kind in ("prompt_standard", "prompt_combat"):
                d = evt.data
                updates: dict[str, Any] = {
                    "in_combat": 1 if d.get("in_combat") else 0,
                    "last_prompt": evt.plain,
                }
                if d.get("hp_cur") is not None:
                    updates["hp_cur"] = d["hp_cur"]
                if "hp_max" in d:
                    updates["hp_max"] = d["hp_max"]
                new_res: Optional[int] = None
                res_type = d.get("resource_type") or st_before.get("resource_type")
                if "resource_type" in d:
                    if (
                        d["resource_type"] == "bp"
                        and not self.survival.uses_blood_points()
                        and d.get("res1_type")
                        and d.get("res1_type") != "bp"
                    ):
                        res_type = d["res1_type"]
                        updates["resource_type"] = d["res1_type"]
                        updates["resource_cur"] = d["mana_cur"]
                        updates["resource_max"] = d["mana_max"]
                        new_res = int(d["mana_cur"])
                    else:
                        updates["resource_type"] = d["resource_type"]
                        updates["resource_cur"] = d["resource_cur"]
                        if "resource_max" in d:
                            updates["resource_max"] = d["resource_max"]
                        new_res = int(d["resource_cur"])
                if "bp_cur" in d and self.survival.uses_blood_points():
                    res_type = "bp"
                    updates["resource_type"] = "bp"
                    updates["resource_cur"] = d["bp_cur"]
                    if "bp_max" in d:
                        updates["resource_max"] = d["bp_max"]
                    new_res = int(d["bp_cur"])

                for k in (
                    "mv_cur",
                    "mv_max",
                    "room_vnum",
                    "alignment",
                    "alignment_label",
                    "xp_cur",
                    "xp_needed",
                    "time_of_day",
                    "opponent_condition",
                    "combat_style",
                    "stealth_flags",
                ):
                    if k in d:
                        updates[k] = d[k]
                if "room_vnum" in d:
                    updates["prompt_has_vnum"] = 1
                    new_vn = int(d["room_vnum"])
                    cur_rk = st_before.get("room_key")
                    if new_vn < 1_000_000_000 and cur_rk:
                        m_rk_c = re.match(r"^(-?\d+)::", str(cur_rk))
                        if m_rk_c and int(m_rk_c.group(1)) != new_vn:
                            rm_res = self.db.resolve_room_for_vnum(new_vn)
                            if rm_res:
                                updates["room_key"] = str(rm_res["room_key"])
                                updates["room_title"] = rm_res.get("title")
                                updates["room_area"] = rm_res.get("area")
                            else:
                                updates["room_key"] = f"{new_vn}::Unknown::{(st_before.get('room_area') or 'Unknown Area')}"
                                updates["room_title"] = "Unknown"

                self.db.update_character_vitals(**updates)
                if "xp_needed" in d and st_before.get("level") is not None:
                    self.db.upsert_level_xp_curve(
                        level=int(st_before["level"]),
                        xp_needed=int(d["xp_needed"]),
                        xp_cur_seen=d.get("xp_cur"),
                    )
                self.last_hp_pct = self.current_hp_pct()
                self.last_resource_pct = self.current_resource_pct()

                # Never allow vampire/demon bp to hit 0 silently — record delta & learn refill
                res_delta = (new_res - int(prev_res)) if (new_res is not None and prev_res is not None) else 0
                hp_cur_val = d.get("hp_cur")
                hp_loss = (int(prev_hp) - int(hp_cur_val)) if (prev_hp is not None and hp_cur_val is not None and int(hp_cur_val) < int(prev_hp)) else 0

                is_post_kill_ooc_prompt = (
                    evt.kind == "prompt_standard"
                    and not d.get("in_combat")
                    and self.active_fight is not None
                    and self.active_fight.kill_seen
                    and (hp_loss == 0 or not self.active_fight.has_unflushed_incoming_before_kill)
                )
                if self.active_fight is not None and not is_post_kill_ooc_prompt:
                    if d.get("opponent_condition"):
                        self.active_fight.last_condition = str(d["opponent_condition"])
                    now = self._clock()
                    round_elapsed = max(0.0, now - self.active_fight.last_round_ts)
                    self.active_fight.rounds += 1
                    self.active_fight.round_timings.append(round_elapsed)
                    self.active_fight.last_round_ts = now
                    if prev_hp is not None and d.get("hp_cur") is not None:
                        self.active_fight.hp_samples_observed += 1
                    if res_type:
                        self.active_fight.resource_type = res_type
                    closed_round = self._close_current_round(
                        self.active_fight,
                        prompt_data=d,
                        hp_before=int(prev_hp) if prev_hp is not None else None,
                        res_before=int(prev_res) if prev_res is not None else None,
                        new_res=new_res,
                        res_type=res_type,
                        round_duration=round_elapsed,
                    )
                    if hp_loss > 0:
                        self.active_fight.damage_taken += hp_loss
                        self.active_fight.round_damages.append(hp_loss)
                        if hp_loss > self.active_fight.max_burst:
                            self.active_fight.max_burst = hp_loss
                        hp_max_chk = d.get("hp_max") or st_before.get("hp_max")
                        had_incoming_hit = bool(
                            closed_round.get("opponents")
                            or (closed_round.get("event_counts") or {}).get("player_damage_received")
                        )
                        if had_incoming_hit and hp_loss > self.active_fight.round_worst:
                            self.active_fight.round_worst = hp_loss
                        if (
                            not self._maul_flee_pending
                            and had_incoming_hit
                            and hp_max_chk
                            and int(hp_max_chk) > 0
                            and hp_loss >= int(math.ceil(0.35 * float(hp_max_chk)))
                        ):
                            self.handle_maul_event(
                                room_key=st_before.get("room_key") or self.active_fight.room_key,
                                mob_name=self.active_fight.mob_name,
                                damage=hp_loss,
                                hp_max=int(hp_max_chk),
                            )
                    else:
                        self.active_fight.round_damages.append(0)
                    if res_delta < 0:
                        self.active_fight.resource_used += abs(res_delta)
                    elif res_delta > 0:
                        self.active_fight.resource_gained += res_delta
                        if res_type == "bp" and self.active_fight.last_action_line:
                            self.survival.learn_refill_from_combat_line(
                                char_class,
                                self.active_fight.last_action_line,
                                bp_delta=res_delta,
                                action_used=self.active_fight.last_action_cmd,
                            )

                if d.get("hp_cur") is not None and int(d["hp_cur"]) <= 0 and self.active_fight is not None:
                    fight_snap = self.active_fight
                    death_vn = d.get("room_vnum") or fight_snap.room_vnum or st_before.get("room_vnum")
                    rk_death = fight_snap.room_key or st_before.get("room_key")
                    self.survival.start_corpse_timer(
                        room_vnum=death_vn,
                        room_key=rk_death,
                    )
                    if rk_death and hasattr(self.survival, "is_corpse_unrecoverable"):
                        unrec, unrec_why = self.survival.is_corpse_unrecoverable(rk_death)
                        if unrec or "ankheg" in fight_snap.mob_name.lower():
                            cr = self.db.get_kv("corpse_recovery") or {}
                            if isinstance(cr, dict):
                                cr["unrecoverable"] = True
                                cr["supplicate_only"] = True
                                cr["reason"] = unrec_why or f"death_near_{fight_snap.mob_name}"
                                self.db.set_kv("corpse_recovery", cr)
                    self._finalize_fight("death", notes="hp_cur reached 0")
                    self._handle_death_side_effects(
                        notes="hp_cur reached 0",
                        st_snapshot=st_before,
                        fight_snapshot=fight_snap,
                    )
                elif (
                    self.active_fight is None
                    and evt.kind == "prompt_standard"
                    and not d.get("in_combat")
                    and getattr(self.catalogue, "_pending_kill", None) is not None
                ):
                    self.catalogue.flush_pending_kill()
                elif (
                    self.active_fight is not None
                    and evt.kind == "prompt_standard"
                    and not d.get("in_combat")
                ):
                    if self.active_fight.kill_seen:
                        self._finalize_fight(
                            "victory",
                            notes=f"prompt_out_of_combat_after_kill:{self.active_fight.mob_name}",
                        )
                    elif (
                        d.get("format") != "starter_normal"
                        and bool(st_before.get("in_combat"))
                    ):
                        self._finalize_fight(
                            "unknown",
                            notes="prompt_dropped_out_of_combat",
                        )

                entry_ctx = self.db.get_kv("last_room_entry")
                if isinstance(entry_ctx, dict) and entry_ctx.get("round_open"):
                    entry_ctx["round_open"] = False
                    self.db.set_kv("last_room_entry", entry_ctx)

                emitted.append({"kind": evt.kind, "hp_pct": self.last_hp_pct, "resource_pct": self.last_resource_pct})
                continue

            if evt.kind in ("level_up", "level_up_gains"):
                d = evt.data
                lvl_updates: dict[str, Any] = {}
                if evt.kind == "level_up":
                    if d.get("level") is not None:
                        lvl_updates["level"] = int(d["level"])
                    elif st_before.get("level") is not None:
                        lvl_updates["level"] = int(st_before["level"]) + 1
                for k in ("hp_max", "resource_type", "resource_max", "mv_max"):
                    if k in d and d[k] is not None:
                        lvl_updates[k] = d[k]
                if d.get("practice_points") is not None:
                    lvl_updates["practice_points"] = int(d["practice_points"])
                elif d.get("practices_gain"):
                    lvl_updates["practice_points"] = int(st_before.get("practice_points") or 0) + int(d["practices_gain"])
                if d.get("train_points") is not None:
                    lvl_updates["train_points"] = int(d["train_points"])
                elif d.get("trains_gain"):
                    lvl_updates["train_points"] = int(st_before.get("train_points") or 0) + int(d["trains_gain"])
                if lvl_updates:
                    self.db.update_character_vitals(**lvl_updates)
                emitted.append({"kind": evt.kind, **lvl_updates})
                continue

            status_hit = self._inspect_buff_and_debuff_line(evt.plain)
            if status_hit is not None:
                if self.active_fight is not None and evt.kind in ("unknown", "spell_affect", "combat_dot"):
                    self._record_fight_event(self.active_fight, evt)
                emitted.append(status_hit)
                if evt.kind in ("unknown", "spell_affect"):
                    continue

            if self.survival is not None and hasattr(self.survival, "record_stomach_text"):
                p_low = evt.plain.lower()
                if any(
                    tok in p_low
                    for tok in (
                        "long thirst quenching drink",
                        "nearing its capacity",
                        "stomach cannot contain any more",
                        "you quaff ",
                        "you are full.",
                    )
                ):
                    self.survival.record_stomach_text(evt.plain)

            if evt.kind in ("unknown", "combat_outgoing", "command_failure"):
                dur_hit = self._inspect_durability_line(evt.plain)
                if dur_hit is not None:
                    if self.active_fight is not None:
                        self._record_fight_event(self.active_fight, evt)
                    emitted.append(dur_hit)
                    continue

            if evt.kind == "combat_outgoing":
                entry_ctx = self.db.get_kv("last_room_entry")
                if isinstance(entry_ctx, dict) and entry_ctx.get("round_open"):
                    entry_ctx["round_open"] = False
                    self.db.set_kv("last_room_entry", entry_ctx)
                target = evt.data.get("target", "unknown mob")
                fight = self._ensure_fight(target)
                self._add_enemy(fight, target)
                fight.damage_dealt_events += 1
                fight.last_action_line = evt.plain
                self._record_fight_event(fight, evt)
                if evt.plain.lower().startswith("your absorb "):
                    self.survival.learn_refill_from_combat_line(
                        char_class, evt.plain, bp_delta=0, action_used="absorb"
                    )
                self.catalogue.process_game_lines([evt.plain], flush_pending_kill=False)
                emitted.append({"kind": evt.kind, "target": target})
                continue

            if evt.kind == "combat_incoming":
                attacker = evt.data.get("attacker", "unknown mob")
                bot_started = bool(self.active_fight and self.active_fight.damage_dealt_events > 0)
                entry_ctx = self.db.get_kv("last_room_entry")
                entry_open = bool(isinstance(entry_ctx, dict) and entry_ctx.get("round_open"))
                if entry_open:
                    entry_ctx["round_open"] = False
                    self.db.set_kv("last_room_entry", entry_ctx)
                    if not bot_started:
                        self.catalogue.detect_entry_aggro(
                            attacker,
                            entry_ctx.get("room_key") or st_before.get("room_key"),
                            entry_round_open=True,
                            bot_initiated=False,
                        )
                if self.ladder is not None and not bot_started:
                    self.ladder.record_mob_attack(
                        attacker,
                        bot_initiated=False,
                        room_key=(entry_ctx.get("room_key") if isinstance(entry_ctx, dict) else None)
                        or st_before.get("room_key"),
                        area=st_before.get("room_area"),
                        entry_round_open=entry_open,
                    )
                fight = self._ensure_fight(attacker)
                self._add_enemy(fight, attacker)
                self._record_fight_event(fight, evt)
                inc_amt = evt.data.get("amount")
                inc_verb = str(evt.data.get("verb") or "").strip().lower()
                inc_hp_max = st_before.get("hp_max")
                numeric_maul = bool(
                    inc_amt is not None
                    and inc_hp_max
                    and int(inc_hp_max) > 0
                    and int(inc_amt) >= int(math.ceil(0.35 * float(inc_hp_max)))
                )
                verb_only_maul = bool(inc_amt is None and inc_verb in self._MAUL_SEVERE_VERBS)
                if not self._maul_flee_pending and (numeric_maul or verb_only_maul):
                    self.handle_maul_event(
                        room_key=st_before.get("room_key") or fight.room_key,
                        mob_name=attacker,
                        damage=int(inc_amt) if inc_amt is not None else None,
                        hp_max=int(inc_hp_max) if inc_hp_max else None,
                        verb=evt.data.get("verb"),
                    )
                self.catalogue.process_game_lines([evt.plain])
                emitted.append({"kind": evt.kind, "attacker": attacker, "enemy_count": len(fight.enemies)})
                continue

            if evt.kind == "combat_miss":
                actor_m = str(evt.data.get("actor") or "").strip()
                target_m = str(evt.data.get("target") or "").strip()
                mob_cand = actor_m if (actor_m and actor_m.lower() != "player") else target_m
                if mob_cand and mob_cand.lower() != "player":
                    fight = self._ensure_fight(mob_cand)
                    self._add_enemy(fight, mob_cand)
                    self._record_fight_event(fight, evt)
                elif self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt)
                emitted.append({"kind": evt.kind, "actor": actor_m or None, "target": target_m or None})
                continue

            if evt.kind == "combat_avoidance":
                actor_a = str(evt.data.get("actor") or evt.data.get("mob") or "").strip()
                if actor_a and actor_a.lower() != "player":
                    fight = self._ensure_fight(actor_a)
                    self._add_enemy(fight, actor_a)
                    self._record_fight_event(fight, evt)
                elif self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt)
                emitted.append({"kind": evt.kind, "action": evt.data.get("action"), "mob": actor_a or None})
                continue

            if evt.kind == "combat_heal":
                if self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt)
                emitted.append({"kind": evt.kind, "amount": evt.data.get("amount")})
                continue

            if evt.kind == "combat_regen":
                if self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt)
                emitted.append({"kind": evt.kind, "amount": evt.data.get("amount")})
                continue

            if evt.kind == "combat_dot":
                if self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt)
                emitted.append({"kind": evt.kind, "amount": evt.data.get("amount")})
                continue

            if evt.kind == "combat_resist":
                imm_hit = self._inspect_mob_immunity_line(evt.plain)
                if self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt)
                if imm_hit is not None:
                    emitted.append(imm_hit)
                else:
                    emitted.append({"kind": evt.kind, **evt.data})
                continue

            if evt.kind == "combat_skill_fail":
                if self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt)
                emitted.append({"kind": evt.kind, **evt.data})
                continue

            if evt.kind == "combat_death":
                fight_snap = self.active_fight
                if fight_snap is not None:
                    self._record_fight_event(
                        fight_snap,
                        evt,
                        post_kill_override=bool(fight_snap.kill_seen),
                    )
                st = self.db.get_character_state()
                existing_cr = self.db.get_kv("corpse_recovery") or {}
                if not (isinstance(existing_cr, dict) and existing_cr.get("active") and existing_cr.get("room_vnum") is not None):
                    rk_death = st.get("room_key")
                    self.survival.start_corpse_timer(
                        room_vnum=st.get("room_vnum"),
                        room_key=rk_death,
                    )
                else:
                    rk_death = existing_cr.get("room_key") or st.get("room_key")
                if rk_death:
                    self.db.flag_room_dangerous(rk_death, "character_death")
                if rk_death and hasattr(self.survival, "is_corpse_unrecoverable"):
                    unrec, unrec_why = self.survival.is_corpse_unrecoverable(rk_death)
                    if unrec or (fight_snap and "ankheg" in fight_snap.mob_name.lower()):
                        cr = self.db.get_kv("corpse_recovery") or {}
                        if isinstance(cr, dict):
                            cr["unrecoverable"] = True
                            cr["supplicate_only"] = True
                            cr["reason"] = unrec_why or "death_near_ankheg"
                            self.db.set_kv("corpse_recovery", cr)
                if self.active_fight is not None:
                    self._finalize_fight("death", notes="You have been KILLED!!")
                self._handle_death_side_effects(
                    notes="You have been KILLED!!",
                    st_snapshot=st_before,
                    fight_snapshot=fight_snap,
                )
                emitted.append({"kind": "death"})
                continue

            if evt.kind == "spell_affect":
                phase = str((evt.data or {}).get("affect_phase") or "").strip().lower()
                aff_nm = str((evt.data or {}).get("affect_name") or "").strip().lower()
                pol = str((evt.data or {}).get("affect_polarity") or "buff").strip().lower()
                dur_meas = None
                if phase in ("applied", "removed") and aff_nm:
                    dur_meas = self._track_affect_duration(phase, aff_nm, polarity=pol)
                if self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt)
                emitted.append({"kind": evt.kind, **evt.data, **({"duration_sec": dur_meas} if dur_meas is not None else {})})
                continue

            if evt.kind == "combat_condition":
                target = evt.data["target"]
                cond = evt.data["condition"]
                fight = self._ensure_fight(target)
                self._add_enemy(fight, target)
                fight.last_condition = cond
                emitted.append({"kind": evt.kind, "target": target, "condition": cond})
                continue

            if evt.kind == "combat_arrival":
                mob = evt.data["mob"]
                st = self.db.get_character_state()
                r_key = st.get("room_key") or "unknown::unknown::unknown"
                roaming_hit = self.ladder is not None and self.ladder.is_roaming_aggro_mob(mob)
                if self.ladder is not None:
                    self.ladder.register_mob_appearance(mob, room_key=r_key)
                if roaming_hit:
                    self.ladder.flag_roaming_threat(
                        mob,
                        direction_from=str(evt.data.get("direction") or ""),
                        room_key=r_key,
                    )
                elif self.active_fight is not None:
                    self._add_enemy(self.active_fight, mob)
                if "theodore dobbins" in mob.lower():
                    self.db.upsert_knat_entity(
                        entity_key="theodore_dobbins",
                        name="Theodore Dobbins",
                        role="theodore_dobbins",
                        room_key=st.get("room_key"),
                        room_vnum=st.get("room_vnum"),
                        is_mobile=True,
                    )
                self.catalogue.record_mob_sighting(
                    mob,
                    r_key,
                    st.get("room_vnum"),
                    st.get("room_area") or "Unknown Area",
                    aggro=True if roaming_hit else (False if is_non_aggro_known_mob(mob) else None),
                )
                emitted.append(
                    {
                        "kind": evt.kind,
                        "mob": mob,
                        "roaming_aggro": roaming_hit,
                        "enemy_count": self.enemy_count(),
                    }
                )
                continue

            if evt.kind == "mob_presence":
                mob = evt.data.get("mob", "").strip()
                roaming_hit = False
                if mob:
                    st = self.db.get_character_state()
                    r_key = st.get("room_key") or "unknown::unknown::unknown"
                    if self.ladder is not None:
                        self.ladder.register_mob_appearance(mob, room_key=r_key)
                        roaming_hit = self.ladder.is_roaming_aggro_mob(mob)
                        if roaming_hit:
                            self.ladder.flag_roaming_threat(mob, room_key=r_key)
                    if "theodore dobbins" in mob.lower():
                        self.db.upsert_knat_entity(
                            entity_key="theodore_dobbins",
                            name="Theodore Dobbins",
                            role="theodore_dobbins",
                            room_key=st.get("room_key"),
                            room_vnum=st.get("room_vnum"),
                            is_mobile=True,
                        )
                    self.catalogue.record_mob_sighting(
                        mob,
                        r_key,
                        st.get("room_vnum"),
                        st.get("room_area") or "Unknown Area",
                        aggro=True if roaming_hit else False,
                    )
                emitted.append({"kind": "mob_presence", "mob": mob, "roaming_aggro": roaming_hit})
                continue

            if evt.kind in ("mob_departure", "mob_fled", "mob_greeting", "mob_tell", "room_ambient", "command_failure"):
                if evt.kind == "mob_departure":
                    dep_mob = str(evt.data.get("mob") or "").strip()
                    dep_dir = str(evt.data.get("direction") or "").strip().lower()
                    st_dep = self.db.get_character_state()
                    rk_dep = st_dep.get("room_key")
                    if dep_mob:
                        self._last_mob_departure = {
                            "mob_name": dep_mob,
                            "direction": dep_dir,
                            "room_key": rk_dep,
                            "ts": self._clock(),
                        }
                    if dep_mob and rk_dep and hasattr(self.db, "record_mob_absent_or_killed"):
                        try:
                            self.db.record_mob_absent_or_killed(
                                dep_mob,
                                rk_dep,
                                reason="absent",
                                area=st_dep.get("room_area"),
                                now_utc=self._now_utc(),
                            )
                        except Exception:
                            pass
                elif evt.kind == "mob_fled":
                    flee_mob = str(evt.data.get("mob") or "").strip()
                    st_f = self.db.get_character_state()
                    rk_f = st_f.get("room_key")
                    flee_dir = None
                    if (
                        self._last_mob_departure
                        and str(self._last_mob_departure.get("mob_name") or "").lower() == flee_mob.lower()
                        and (self._clock() - float(self._last_mob_departure.get("ts") or 0.0)) <= 5.0
                    ):
                        flee_dir = self._last_mob_departure.get("direction")
                    self.last_fled_mob = {
                        "mob_name": flee_mob,
                        "direction": flee_dir,
                        "room_key": rk_f,
                        "ts": self._clock(),
                        "ts_utc": self._now_utc(),
                    }
                    self.db.set_kv("last_fled_mob", dict(self.last_fled_mob))
                    if self.active_fight is not None and flee_mob:
                        for e in list(self.active_fight.enemies):
                            if e.lower() == flee_mob.lower() or flee_mob.lower() in e.lower():
                                self.active_fight.enemies.discard(e)
                        if len(self.active_fight.enemies) == 0:
                            self._finalize_fight("win_mob_fled", notes=f"mob_fled:{flee_mob}:{flee_dir or 'unknown'}")
                if self.active_fight is not None and evt.kind == "command_failure":
                    self._record_fight_event(self.active_fight, evt)
                emitted.append({"kind": evt.kind, **evt.data})
                continue

            if evt.kind == "combat_kill":
                mob_name = evt.data["target"].strip()
                had_fight = self.active_fight is not None
                fight = self._ensure_fight(
                    mob_name,
                    started_mid_fight=not had_fight,
                    identity_confirmed=True,
                )
                if fight.mob_name.lower() in ("unknown mob", "mob", "") or not fight.identity_confirmed:
                    fight.mob_name = mob_name
                    fight.target_keyword = self._keyword_from_mob(mob_name)
                    fight.identity_confirmed = True
                fight.enemies.discard(mob_name)
                for e in list(fight.enemies):
                    if e.lower() == mob_name.lower() or mob_name.lower() in e.lower():
                        fight.enemies.discard(e)
                if len(fight.enemies) == 0:
                    fight.kill_seen = True
                else:
                    # Primary foe died and another mob joined/continued -> reset add_phase round_worst
                    prim_low = (fight.primary_mob_name or fight.mob_name or "").lower()
                    if not fight.add_phase and (mob_name.lower() == prim_low or mob_name.lower() in prim_low):
                        fight.add_phase = True
                        fight.round_worst = 0
                self._record_fight_event(fight, evt, post_kill_override=bool(fight.kill_seen))
                self.catalogue.process_game_lines([evt.plain], flush_pending_kill=False)
                self.db.set_kv("last_killed_mob", mob_name)
                emitted.append({"kind": evt.kind, "target": mob_name})
                continue

            if evt.kind == "combat_xp":
                xp = int(evt.data["xp"])
                self.catalogue.process_game_lines([evt.plain], flush_pending_kill=False)
                if self.active_fight is not None:
                    if xp == 0 and hasattr(self.db, "record_mob_zero_xp"):
                        lvl_now = int(self.db.get_character_state().get("level") or 1)
                        self.db.record_mob_zero_xp(self.active_fight.mob_name, lvl_now)
                    self._record_fight_event(self.active_fight, evt, post_kill_override=True)
                    self.active_fight.xp_gained = xp
                    self.active_fight.xp_observed = True
                    self._finalize_fight("victory")
                else:
                    self.catalogue.flush_pending_kill()
                emitted.append({"kind": evt.kind, "xp": xp})
                continue

            if evt.kind in ("combat_loot_coin", "combat_loot_item", "combat_corpse_contents"):
                self.catalogue.process_game_lines([evt.plain], flush_pending_kill=False)
                if self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt, post_kill_override=True)
                elif self._last_finalized_encounter is not None:
                    corpse_of = str(evt.data.get("corpse_of") or "").strip()
                    corpse_norm = normalize_mob_identity(corpse_of)[0] if corpse_of else ""
                    if not corpse_norm or corpse_norm == self._last_finalized_encounter.get("norm_mob"):
                        info_l = classify_combat_event(evt, in_combat=False)
                        self._last_finalized_encounter["seq"] = int(self._last_finalized_encounter["seq"]) + 1
                        self.db.record_combat_round_event(
                            encounter_id=self._last_finalized_encounter["encounter_id"],
                            encounter_uid=self._last_finalized_encounter["encounter_uid"],
                            round_id=None,
                            round_num=None,
                            post_kill_window=True,
                            utc_epoch=self._now_utc(),
                            seq_in_fight=int(self._last_finalized_encounter["seq"]),
                            category=info_l["category"],
                            event_kind=info_l["event_kind"],
                            actor=info_l.get("actor"),
                            target=info_l.get("target"),
                            attributed_mob=self._last_finalized_encounter.get("mob_name"),
                            attribution_confidence="certain",
                            raw_ansi=evt.raw_ansi,
                            plain_text=evt.plain,
                            observation_source=str(self._last_finalized_encounter.get("source") or "live"),
                        )
                if evt.kind == "combat_loot_item":
                    it_name = str(evt.data.get("item_name") or "").strip()
                    if it_name and not is_coin_text(it_name):
                        if self.active_fight is not None:
                            self.active_fight.loot_items.append(it_name)
                        elif self.last_victory_info is not None:
                            seen = {str(x["name"]).lower() for x in self.last_victory_info["loot_items"]}
                            if it_name.lower() not in seen:
                                self.last_victory_info["loot_items"].append(
                                    {"name": it_name, "in_inventory": True}
                                )
                elif evt.kind == "combat_corpse_contents":
                    raw_items = evt.data.get("items")
                    if raw_items is None:
                        raw_items = [p.strip() for p in str(evt.data.get("contents") or "").split(",") if p.strip()]
                    for part in raw_items:
                        clean_p = str(part).strip()
                        if not clean_p or clean_p.lower().rstrip(".") == "nothing" or is_coin_text(clean_p):
                            continue
                        if self.active_fight is not None:
                            self.active_fight.corpse_items.append(clean_p)
                        elif self.last_victory_info is not None:
                            seen = {str(x["name"]).lower() for x in self.last_victory_info["loot_items"]}
                            if clean_p.lower() not in seen:
                                self.last_victory_info["loot_items"].append(
                                    {"name": clean_p, "in_inventory": False}
                                )
                emitted.append({"kind": evt.kind})
                continue

            if evt.kind == "combat_flee":
                xp_lost = int(evt.data.get("xp_lost", 0))
                if self.active_fight is not None:
                    self._record_fight_event(
                        self.active_fight,
                        evt,
                        post_kill_override=bool(self.active_fight.kill_seen),
                    )
                    self._finalize_fight("fled", notes=f"xp_lost={xp_lost}")
                self.db.update_character_vitals(in_combat=0)
                emitted.append({"kind": evt.kind, "xp_lost": xp_lost})
                continue

            if evt.kind == "hunger":
                self.hunger_pending = True
                emitted.append({"kind": "hunger", "severity": evt.data["severity"]})
                continue

            if evt.kind == "thirst":
                self.thirst_pending = True
                emitted.append({"kind": "thirst", "severity": evt.data["severity"]})
                continue

            if evt.kind == "light_out":
                self.light_out = True
                self.db.set_kv("light_out_pending", True)
                emitted.append({"kind": "light_out", "plain": evt.plain})
                continue

            if evt.kind == "hallucination":
                now_h = self._clock()
                self.hallucinating_until = max(self.hallucinating_until, now_h + 600.0)
                self.db.set_kv("hallucinating_until_utc", self._now_utc() + 600.0)
                emitted.append({"kind": "hallucinating", "plain": evt.plain})
                continue

            if evt.kind == "fumble":
                emitted.append({"kind": "fumble", "plain": evt.plain})
                continue

            imm_hit = self._inspect_mob_immunity_line(evt.plain)
            if imm_hit is not None:
                if self.active_fight is not None:
                    self._record_fight_event(self.active_fight, evt)
                emitted.append(imm_hit)
                continue

            if evt.kind == "unknown":
                low = evt.plain.lower()
                if "you have been killed" in low:
                    fight_snap = self.active_fight
                    if fight_snap is not None:
                        self._record_fight_event(
                            fight_snap,
                            evt,
                            post_kill_override=bool(fight_snap.kill_seen),
                        )
                    st = self.db.get_character_state()
                    existing_cr = self.db.get_kv("corpse_recovery") or {}
                    if not (isinstance(existing_cr, dict) and existing_cr.get("active") and existing_cr.get("room_vnum") is not None):
                        rk_death = st.get("room_key")
                        self.survival.start_corpse_timer(
                            room_vnum=st.get("room_vnum"),
                            room_key=rk_death,
                        )
                    else:
                        rk_death = existing_cr.get("room_key") or st.get("room_key")
                    if rk_death:
                        self.db.flag_room_dangerous(rk_death, "character_death")
                    if rk_death and hasattr(self.survival, "is_corpse_unrecoverable"):
                        unrec, unrec_why = self.survival.is_corpse_unrecoverable(rk_death)
                        if unrec or (fight_snap and "ankheg" in fight_snap.mob_name.lower()):
                            cr = self.db.get_kv("corpse_recovery") or {}
                            if isinstance(cr, dict):
                                cr["unrecoverable"] = True
                                cr["supplicate_only"] = True
                                cr["reason"] = unrec_why or "death_near_ankheg"
                                self.db.set_kv("corpse_recovery", cr)
                    if self.active_fight is not None:
                        self._finalize_fight("death", notes="You have been KILLED!!")
                    self._handle_death_side_effects(
                        notes="You have been KILLED!!",
                        st_snapshot=st_before,
                        fight_snapshot=fight_snap,
                    )
                    emitted.append({"kind": "death"})
                    continue

                if any(
                    tok in low
                    for tok in (
                        "you have completed the quest",
                        "you have completed your quest",
                        "quest completed",
                        "thank you for slaying yigos",
                    )
                ):
                    self.db.set_kv("last_quest_complete_line", evt.plain)
                    emitted.append({"kind": "quest_complete", "plain": evt.plain})
                    continue

                m_disarm = re.search(
                    r"(?:\bDISARMS\s+you\b|\bsends\s+your\s+(.+?)\s+flying\b|\bknocks?\s+your\s+(.+?)\s+from\s+your\s+hand)",
                    evt.plain,
                    re.IGNORECASE,
                )
                if m_disarm:
                    raw_w = (m_disarm.group(1) or m_disarm.group(2) or "").strip()
                    w_kw = self._keyword_from_mob(raw_w) if raw_w else ""
                    if not w_kw or w_kw in ("weapon", "disarms"):
                        for g in self.db.get_equipped_gear():
                            slot_low = str(g.get("slot") or "").lower()
                            if slot_low in ("wield", "wielded", "main_hand", "weapon", "dual_wield"):
                                w_kw = str(g.get("keyword") or self._keyword_from_mob(str(g.get("item_name") or ""))).strip()
                                break
                    self._pending_disarm_weapon = w_kw or "weapon"
                    emitted.append({"kind": "disarm", "weapon": self._pending_disarm_weapon})

                if re.search(
                    r"\b(?:leav(?:es|ing)\s+you\s+stunned|you\s+are\s+stunned|too\s+stunned\s+to\s+(?:move|do\s+that)|knocked\s+off\s+your\s+feet|you\s+are\s+dazed)\b",
                    evt.plain,
                    re.IGNORECASE,
                ):
                    now_s = self._clock()
                    self._wait_state_until = max(self._wait_state_until, now_s + 2.0)
                    self.stunned_until = max(self.stunned_until, now_s + STUN_HOLD_SEC)
                    self.db.set_kv("stun_hold_until_utc", self._now_utc() + STUN_HOLD_SEC)
                    emitted.append({"kind": "stun", "wait_until": self._wait_state_until, "stun_hold_until": self.stunned_until})

                if "attempt to flee" in low and "you flee" not in low:
                    if self.active_fight is not None:
                        self.active_fight.flee_attempted = True
                        self.active_fight.failed_flees += 1
                    emitted.append({"kind": "flee_failed"})

                if LIGHT_OUT_RE.search(evt.plain):
                    self.light_out = True
                    self.db.set_kv("light_out_pending", True)
                    emitted.append({"kind": "light_out", "plain": evt.plain})

                if HALLUC_RE.search(evt.plain):
                    now_h = self._clock()
                    self.hallucinating_until = max(self.hallucinating_until, now_h + 600.0)
                    self.db.set_kv("hallucinating_until_utc", self._now_utc() + 600.0)
                    emitted.append({"kind": "hallucinating", "plain": evt.plain})

                if FUMBLE_RE.search(evt.plain):
                    emitted.append({"kind": "fumble", "plain": evt.plain})

                if self.active_fight is not None and self.blood is not None:
                    from dod_bot_pkg.blood import COMBAT_REFUSAL_RE

                    last_cmd = (self.active_fight.last_action_cmd or "").lower()
                    if "taedium" in last_cmd and COMBAT_REFUSAL_RE.search(evt.plain):
                        self.blood._taedium_refused_in_combat = True
                        self.gate.record_failure(self.active_fight.last_action_cmd or "taedium", evt.plain)

                sp: Optional[str] = None
                if self.active_fight is not None:
                    sp = self._detect_special_attack(evt.plain, self.active_fight)
                    if sp and sp not in self.active_fight.special_attacks:
                        self.active_fight.special_attacks.append(sp)
                    sp_actor: Optional[str] = None
                    if sp:
                        sp_low = sp.lower()
                        for e_cand in self.active_fight.enemies:
                            if e_cand.lower() in sp_low:
                                sp_actor = e_cand
                                break
                        if sp_actor is None and self.active_fight.mob_name.lower() in sp_low:
                            sp_actor = self.active_fight.mob_name
                        elif sp_actor is None and self.active_fight.target_keyword.lower() in sp_low:
                            sp_actor = self.active_fight.mob_name
                    self._record_fight_event(
                        self.active_fight,
                        evt,
                        actor_override=sp_actor,
                        extra_override={"special_attack": True} if sp else None,
                    )

                if not suppress_unknown_log:
                    self.db.log_unknown_line(
                        raw_ansi=evt.raw_ansi,
                        plain_text=evt.plain,
                        context_mode="combat",
                        room_vnum=st_before.get("room_vnum"),
                        in_combat=bool(st_before.get("in_combat")),
                    )
                emitted.append({"kind": "unknown", "plain": evt.plain})

        return emitted

    # ------------------------------------------------------------------
    # Combat Action Selection & Execution (CommandGate + No Repeat Failure)
    # ------------------------------------------------------------------
    _FAR_STRONGER_CONSIDER_RE = re.compile(
        r"\b(?:far stronger|kill you|would annihilate|annihilate you|suicide|"
        r"you are no match|built like a fortress|out of your league|death awaits|"
        r"madness|much stronger than you|certain death)\b",
        re.IGNORECASE,
    )

    def validate_target_safety(
        self,
        target_keyword: str,
        *,
        mob_name: Optional[str] = None,
        room_key: Optional[str] = None,
    ) -> tuple[bool, Optional[str]]:
        """Validate target-level safety before engaging a mob."""
        kw = strip_ansi(str(target_keyword or "")).strip()
        clean_name = strip_ansi(str(mob_name or kw)).strip()
        if not kw or not clean_name:
            return False, "empty_target"

        candidates = [clean_name]
        if kw.lower() != clean_name.lower():
            candidates.append(kw)

        st_now = self.db.get_character_state()
        lvl = int(st_now.get("level") or 1)
        eff_rk = room_key or st_now.get("room_key")

        if eff_rk and hasattr(self.db, "is_room_no_combat") and self.db.is_room_no_combat(eff_rk):
            return False, "no_combat_room"

        if re.search(
            r"\b(?:shopkeepers?|merchant|grocer|armourer|armorer|weaponsmith|blacksmith|"
            r"vendor|barkeep|innkeeper|bartender|tanner|jeweler|apothecary|healers?|"
            r"guildmasters?|guild\s+masters?|skills?\s+masters?|trainer|adept|gurg|hilorex|oleidon|"
            r"bankers?|postmaster|postman|clerk|questmaster)\b",
            clean_name,
            re.IGNORECASE,
        ):
            return False, "service_or_quest_npc"

        if self.knat_survey is not None and any(self.knat_survey.is_guard_mob(c) for c in candidates):
            ok_g, why_g = self.knat_survey.can_attack_guard()
            if not ok_g:
                return False, why_g or "guard_hunting_disabled"
        elif any(re.search(r"\b(?:cityguards?|town guards?|guards?|sentinels?|watchm[ae]n)\b", c, re.IGNORECASE) for c in candidates):
            return False, "guard_hunting_disabled"

        if self.ladder is not None and any(self.ladder.is_roaming_aggro_mob(c) for c in candidates):
            return False, "never_engage_roaming_aggro"
        if any(self.db.match_roaming_aggro(c) is not None for c in candidates):
            return False, "never_engage_roaming_aggro"

        if hasattr(self.db, "is_mob_permanently_avoided") and any(
            self.db.is_mob_permanently_avoided(c) for c in candidates
        ):
            return False, "permanent_avoid"
        if hasattr(self.db, "is_mob_flee_avoided") and any(
            self.db.is_mob_flee_avoided(c, lvl) for c in candidates
        ):
            return False, "fled_previously_wait_level_up"
        if hasattr(self.db, "is_mob_zero_xp") and any(
            self.db.is_mob_zero_xp(c, lvl) for c in candidates
        ):
            return False, "zero_xp_mob"

        bare = re.sub(r"^(?:a|an|the)\s+", "", clean_name, flags=re.IGNORECASE).strip()
        mob_row = self.db.conn.execute(
            "SELECT * FROM mobs WHERE LOWER(name) IN (LOWER(?), LOWER(?), LOWER(?)) LIMIT 1",
            (clean_name, bare, kw),
        ).fetchone()
        if mob_row:
            ctext = str(mob_row["consider_text"] or "")
            if ctext and self._FAR_STRONGER_CONSIDER_RE.search(ctext):
                return False, "consider_far_stronger"
            mlvl = mob_row["mob_level"]
            if mlvl is not None and int(mlvl) >= lvl + 4:
                return False, f"mob_level_{mlvl}_too_high_for_{lvl}"
            if mob_row["mob_alignment"] and not self.is_mob_alignment_safe(mob_row["mob_alignment"]):
                return False, "alignment_unsafe"

        if self.bosses is not None:
            rk = eff_rk
            danger = self.bosses.compute_mob_danger(
                bare or clean_name, area=st_now.get("room_area"), room_key=rk
            )
            if danger.far_stronger:
                return False, "boss_engine_far_stronger"

        return True, None

    async def _try_combat_heal(
        self,
        heal_opt: dict[str, Any],
        *,
        cd_prefix: str,
        outcome_label: str,
        reason: Optional[str],
    ) -> Optional[dict[str, Any]]:
        from dod_bot_pkg.supplies import (
            CONSUMABLE_NOEFFECT_RE,
            CONSUMABLE_PERM_REJECT_RE,
            CONSUMABLE_STOMACH_FULL_RE,
        )

        h_cmd = str(heal_opt["command"])
        cd_key = f"{cd_prefix}:{str(heal_opt['name']).lower()}"
        if self.gate.is_on_cooldown(cd_key):
            return None
        try:
            hres = await self.gate.send(h_cmd, cooldown_key=cd_key)
        except FailedActionError:
            return None
        for line in hres.lines:
            self.feed_line(line)
        joined = "\n".join(strip_ansi(l) for l in (hres.lines or []))
        if heal_opt.get("kind") == "consumable":
            if CONSUMABLE_STOMACH_FULL_RE.search(joined):
                if self.supplies is not None and hasattr(self.supplies, "record_stomach_event"):
                    self.supplies.record_stomach_event(joined)
                elif self.survival is not None and hasattr(self.survival, "record_stomach_text"):
                    self.survival.record_stomach_text(joined)
                return None
            if CONSUMABLE_NOEFFECT_RE.search(joined) or CONSUMABLE_PERM_REJECT_RE.search(joined):
                return None
            if not joined.strip():
                return None
        if hres.outcome != "ok":
            return None
        if heal_opt.get("kind") != "consumable":
            # CommandGate transport success is not proof that the server cast
            # succeeded. Require an explicit healing/regeneration event and
            # reject any recognized spell/skill failure line.
            clean_lines = [strip_ansi(line).strip() for line in (hres.lines or [])]
            if any(COMBAT_SKILL_FAIL_RE.match(line) for line in clean_lines):
                return None
            if not any(
                COMBAT_HEAL_RE.match(line) or COMBAT_REGEN_RE.match(line)
                for line in clean_lines
            ):
                return None
        if self.run_analyzer is not None:
            self.run_analyzer.record_heal_cast()
            if heal_opt.get("kind") == "consumable":
                self.run_analyzer.record_consumable_used()
        if heal_opt.get("kind") == "consumable" and heal_opt.get("item_key"):
            if str(heal_opt.get("item_type") or "").lower() == "potion" and self.survival is not None and hasattr(self.survival, "record_stomach_text"):
                self.survival.record_stomach_text(joined)
            self.db.decrement_consumable(heal_opt["item_key"], 1)
        if self.active_fight is not None:
            self.active_fight.actions.append(h_cmd)
            self.active_fight.last_action_cmd = h_cmd
        return {"action": h_cmd, "outcome": outcome_label, "reason": reason}

    async def run_combat_step(
        self,
        target_keyword: str,
        actions: list[CombatActionSpec],
        *,
        inventory_lines: Optional[list[str]] = None,
        room_lines: Optional[list[str]] = None,
        allow_flee: Optional[bool] = None,
        trusted_players: Optional[Any] = None,
        equipped_weapon_type: Optional[str] = None,
        mob_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Execute one autonomous combat decision strictly via CommandGate."""
        # 0. Hunger/thirst handled strictly via Prompt 4 planner
        if self.hunger_pending and not self.db.get_character_state().get("in_combat"):
            await self.survival.satisfy_hunger(
                inventory_lines=inventory_lines, room_lines=room_lines
            )
            self.hunger_pending = False
        if self.thirst_pending and not self.db.get_character_state().get("in_combat"):
            await self.survival.satisfy_thirst(
                room_lines=room_lines, inventory_lines=inventory_lines
            )
            self.thirst_pending = False

        now_lag = self._clock()
        if now_lag < self._wait_state_until:
            return {
                "action": None,
                "outcome": "waiting_combat_lag",
                "wait_remaining": round(self._wait_state_until - now_lag, 2),
            }

        if self._pending_disarm_weapon:
            w_kw = self._pending_disarm_weapon
            self._pending_disarm_weapon = None
            try:
                await self.gate.send(
                    f"get {w_kw}",
                    cooldown_key=f"combat:disarm_get:{w_kw}",
                    respect_cooldown=False,
                )
                wres = await self.gate.send(
                    f"wield {w_kw}",
                    cooldown_key=f"combat:disarm_wield:{w_kw}",
                    respect_cooldown=False,
                )
                for ln in (wres.lines or []):
                    self.feed_line(ln)
            except FailedActionError:
                pass
            return {"action": f"wield {w_kw}", "outcome": "rearmed", "weapon": w_kw}

        # 0.5 Pre-engagement guard & roaming aggro blocks + safety + readiness gate
        st_now = self.db.get_character_state()
        eff_mob_name = strip_ansi(
            str(
                mob_name
                or (self.active_fight.mob_name if self.active_fight else "")
                or (self.db.get_kv("active_hunt_target") or "")
                or target_keyword
            )
        ).strip()
        if self.knat_survey is not None and (
            self.knat_survey.is_guard_mob(target_keyword)
            or (eff_mob_name and self.knat_survey.is_guard_mob(eff_mob_name))
        ):
            ok_g, why_g = self.knat_survey.can_attack_guard()
            if not ok_g:
                return {
                    "action": "blocked",
                    "outcome": "guard_hunting_disabled",
                    "reason": why_g,
                }
        if (
            self.ladder is not None
            and (
                self.ladder.is_roaming_aggro_mob(target_keyword)
                or (eff_mob_name and self.ladder.is_roaming_aggro_mob(eff_mob_name))
            )
            and self.active_fight is None
            and not st_now.get("in_combat")
        ):
            return {
                "action": "retreat",
                "outcome": "roaming_aggro_avoided",
                "reason": "never_engage_roaming_aggro",
            }
        if self.active_fight is None and not st_now.get("in_combat"):
            if self.bosses is not None:
                scout = await self.bosses.scout_mob(
                    target_keyword,
                    eff_mob_name or target_keyword,
                    target_room_key=st_now.get("room_key"),
                )
                if not scout.get("allow_engage", True):
                    return {
                        "action": "scout_abort",
                        "outcome": "blocked_by_boss_readiness",
                        "reason": scout.get("block_reason"),
                    }
            safe_ok, safe_why = self.validate_target_safety(
                target_keyword,
                mob_name=eff_mob_name or target_keyword,
                room_key=st_now.get("room_key"),
            )
            if not safe_ok:
                return {
                    "action": "blocked",
                    "outcome": "target_safety_blocked",
                    "reason": safe_why,
                }

        # 1. Life-or-death heal-first-if-burst-allows vs flee check
        if self.bosses is not None and self.active_fight is not None:
            surv_dec = self.bosses.decide_survival_action(
                mob_name=self.active_fight.mob_name,
                fight_max_burst=self.active_fight.max_burst,
                enemy_count=self.enemy_count(),
                outnumbered_threshold=self.config.outnumbered_threshold,
                allow_flee=allow_flee,
            )
            if surv_dec["action"] == "heal":
                healed = await self._try_combat_heal(
                    surv_dec["heal_option"],
                    cd_prefix="combat:heal",
                    outcome_label="healed",
                    reason=surv_dec.get("reason"),
                )
                if healed is not None:
                    return healed

        flee_needed, flee_reason = self.should_flee()
        if flee_needed:
            if allow_flee is False:
                if self.bosses is not None:
                    heal_opt = self.bosses._find_available_heal_option()
                    if heal_opt is not None:
                        healed = await self._try_combat_heal(
                            heal_opt,
                            cd_prefix="combat:noflee_heal",
                            outcome_label="healed_instead_of_flee",
                            reason=flee_reason,
                        )
                        if healed is not None:
                            return healed
                # Do not send `flee` or `recall` in strict no-flee mode; continue combat
            else:
                await self.ensure_flee_helps_read()
                unsafe_flee, unsafe_reason = self.is_flee_unsafe_here(st_now.get("room_key"))
                if unsafe_flee:
                    # Never send random-direction `flee` when adjacent to Ankheg / danger room.
                    if self.bosses is not None:
                        heal_opt = self.bosses._find_available_heal_option()
                        if heal_opt is not None:
                            healed = await self._try_combat_heal(
                                heal_opt,
                                cd_prefix="combat:safe_heal",
                                outcome_label="healed_instead_of_flee",
                                reason=unsafe_reason,
                            )
                            if healed is not None:
                                return healed
                    if self.survival.supplies is None and self.supplies is not None:
                        self.survival.supplies = self.supplies
                    rec_res = await self.survival.attempt_recall_escape(cooldown_key="combat:safe_recall")
                    if rec_res.get("recalled"):
                        for line in rec_res.get("lines") or []:
                            self.feed_line(line)
                        cmd_used = str(rec_res.get("command") or "recall")
                        esc_area = st_now.get("room_area") or (self.active_fight.area if self.active_fight else None)
                        if self.area_readiness is not None and esc_area and hasattr(self.area_readiness, "record_verified_area_escape"):
                            self.area_readiness.record_verified_area_escape(str(esc_area), method=cmd_used)
                        if self.active_fight is not None:
                            self.active_fight.flee_attempted = True
                            self.active_fight.actions.append(cmd_used)
                            self._finalize_fight("recalled", notes=unsafe_reason)
                        return {
                            "action": cmd_used,
                            "outcome": "recalled_instead_of_flee",
                            "method": rec_res.get("method"),
                            "reason": unsafe_reason,
                        }
                    # Fight on rather than risking random flee into Ankheg
                else:
                    pre_flee_room_key = st_now.get("room_key")
                    try:
                        if self.active_fight is not None:
                            self.active_fight.flee_attempted = True
                        fres = await self.gate.send("flee", cooldown_key="combat:flee")
                        for line in fres.lines:
                            self.feed_line(line, suppress_unknown_log=True)
                        joined_flee = " ".join(strip_ansi(l).lower() for l in (fres.lines or []))
                        if any(p in joined_flee for p in ("too stunned to do that", "hurt far too bad")):
                            if hasattr(self.gate, "clear_cooldown"):
                                self.gate.clear_cooldown("combat:flee")
                            if self.active_fight is not None:
                                self.active_fight.actions.append("PAUSED:flee(stun_or_incap)")
                            return {
                                "action": "flee",
                                "outcome": "incapacitated_or_stunned",
                                "reason": "stunned_or_incapacitated",
                                "lines": fres.lines,
                            }
                        if fres.outcome == "ok":
                            if pre_flee_room_key:
                                self.db.set_kv("last_fled_from_room_key", pre_flee_room_key)
                            esc_area = st_now.get("room_area") or (self.active_fight.area if self.active_fight else None)
                            if self.area_readiness is not None and esc_area and hasattr(self.area_readiness, "record_verified_area_escape"):
                                self.area_readiness.record_verified_area_escape(str(esc_area), method="flee")
                            if self.active_fight is not None:
                                self.active_fight.actions.append("flee")
                                self._finalize_fight("fled", notes=flee_reason)
                            return {
                                "action": "flee",
                                "outcome": "fled",
                                "reason": flee_reason,
                                "fled_from_room_key": pre_flee_room_key,
                            }
                    except FailedActionError as exc:
                        if self.active_fight is not None:
                            self.active_fight.failed_flees += 1
                        if self.survival.supplies is None and self.supplies is not None:
                            self.survival.supplies = self.supplies
                        rec_res = await self.survival.attempt_recall_escape(
                            cooldown_key="combat:flee_recall",
                            fled_from_room_key=pre_flee_room_key,
                        )
                        if rec_res.get("recalled"):
                            for line in rec_res.get("lines") or []:
                                self.feed_line(line)
                            cmd_used = str(rec_res.get("command") or "recall")
                            esc_area = st_now.get("room_area") or (self.active_fight.area if self.active_fight else None)
                            if self.area_readiness is not None and esc_area and hasattr(self.area_readiness, "record_verified_area_escape"):
                                self.area_readiness.record_verified_area_escape(str(esc_area), method=cmd_used)
                            if self.active_fight is not None:
                                self.active_fight.actions.append(cmd_used)
                                self._finalize_fight("recalled", notes=flee_reason)
                            return {
                                "action": cmd_used,
                                "outcome": "recalled_instead_of_flee",
                                "method": rec_res.get("method"),
                                "reason": flee_reason,
                            }
                        return {"action": "flee", "outcome": "blocked", "reason": str(exc)}
                    if self.survival.supplies is None and self.supplies is not None:
                        self.survival.supplies = self.supplies
                    rec_res = await self.survival.attempt_recall_escape(
                        cooldown_key="combat:flee_recall",
                        fled_from_room_key=pre_flee_room_key,
                    )
                    if rec_res.get("recalled"):
                        for line in rec_res.get("lines") or []:
                            self.feed_line(line)
                        cmd_used = str(rec_res.get("command") or "recall")
                        if self.active_fight is not None:
                            self.active_fight.actions.append(cmd_used)
                            self._finalize_fight("recalled", notes=flee_reason)
                        return {
                            "action": cmd_used,
                            "outcome": "recalled_instead_of_flee",
                            "method": rec_res.get("method"),
                            "reason": flee_reason,
                        }

        # 2. Early bp refill check for Vampire / Demon
        in_combat_now = bool(self.db.get_character_state().get("in_combat")) or (self.active_fight is not None)
        if self.blood is not None and self.blood.uses_blood() and (
            self.blood.is_bp_below_buffer() or self.blood.is_low_bp()
        ):
            b_res = await self.blood.execute_blood_skill(
                mob_name=target_keyword,
                target_kw=target_keyword,
                in_combat=in_combat_now,
                prefer_initiate=not in_combat_now,
            )
            if b_res.get("ok"):
                cmd_used = str(b_res.get("command") or "")
                if self.active_fight is None:
                    self._ensure_fight(target_keyword, target_keyword)
                if self.active_fight is not None and cmd_used:
                    self.active_fight.actions.append(cmd_used)
                    self.active_fight.last_action_cmd = cmd_used
                return {
                    "action": cmd_used or "blood_skill",
                    "outcome": "refilled_bp",
                    "skill": b_res.get("skill"),
                    "bp_gain": b_res.get("bp_gain", 0),
                }
        elif self.survival.needs_early_bp_refill(self.config.bp_early_refill_pct):
            refill_res = await self.survival.refill_bp_early(target_mob=target_keyword)
            if refill_res.satisfied:
                if self.active_fight is not None and refill_res.commands_tried:
                    cmd_used = refill_res.commands_tried[-1]
                    self.active_fight.actions.append(cmd_used)
                    self.active_fight.last_action_cmd = cmd_used
                return {
                    "action": refill_res.commands_tried[-1] if refill_res.commands_tried else "bp_refill",
                    "outcome": "refilled_bp",
                    "source": refill_res.source_used,
                }

        # 2.5 Cure harmful active debuffs if an unlocked cure spell is ready and safe
        cure_res = await self.cure_debuffs_if_possible()
        if cure_res.get("cured"):
            cmd_used = str(cure_res["commands"][-1])
            if self.active_fight is not None:
                self.active_fight.actions.append(cmd_used)
                self.active_fight.last_action_cmd = cmd_used
            return {
                "action": cmd_used,
                "outcome": "cured_debuff",
                "cured": cure_res["cured"],
            }

        # 2.75 Rescue trusted ally if following/grouped and ally is in combat need
        in_combat_now = bool(self.db.get_character_state().get("in_combat")) or (self.active_fight is not None)
        if in_combat_now:
            rescue_res = await self.try_rescue_trusted_ally(
                trusted_players=trusted_players,
                recent_lines=self._recent_fight_lines,
            )
            if rescue_res.get("rescued"):
                cmd_used = str(rescue_res.get("command") or "rescue")
                if self.active_fight is not None:
                    self.active_fight.actions.append(cmd_used)
                    self.active_fight.last_action_cmd = cmd_used
                return {
                    "action": cmd_used,
                    "outcome": "rescued_ally",
                    "ally": rescue_res.get("ally"),
                    "lines": rescue_res.get("lines") or [],
                }

        # 3. Choose first non-cooldown, non-failed, bp-safe action; on failure switch immediately
        fight = self.active_fight
        in_combat_now = bool(self.db.get_character_state().get("in_combat")) or (fight is not None)
        low_bp_mode = bool(self.blood is not None and self.blood.is_low_bp())
        eff_mob_name = (fight.mob_name if fight else None) or target_keyword
        eff_weapon_type = (
            equipped_weapon_type
            or (self.db.get_kv("equipped_weapon_type") if hasattr(self.db, "get_kv") else None)
            or ""
        )
        eff_weapon_low = str(eff_weapon_type).strip().lower()
        knowledge_immune_actions: set[str] = set()
        if self.knowledge is not None and eff_mob_name:
            try:
                g_mob = self.knowledge.get_effective_guidance(
                    eff_mob_name,
                    domain="combat_mechanic",
                )
                knowledge_immune_actions = {
                    str(a).strip().lower() for a in (g_mob.get("immune_actions") or [])
                }
            except Exception:
                knowledge_immune_actions = set()

        for spec in actions:
            cmd = spec.format_cmd(target_keyword)
            cmd_low = cmd.strip().lower()
            cd_key = f"combat:action:{spec.cooldown_key}"

            # Rule: NEVER send Mudlet alias `tae`
            if cmd_low.split()[:1] == ["tae"]:
                continue
            # Rule: `taedium` ONLY used to initiate combat, NEVER while already fighting
            if in_combat_now and "taedium" in cmd_low:
                continue

            # Positional & weapon-type gates (backstab = OOC + pierce; circle = in-combat)
            if getattr(spec, "requires_out_of_combat", False) and in_combat_now:
                continue
            if getattr(spec, "requires_in_combat", False) and not in_combat_now:
                continue
            if getattr(spec, "requires_pierce_weapon", False) and eff_weapon_low not in _PIERCE_WEAPON_TYPES:
                continue

            # MinPos & required combat_style gating (e.g. from `slist`: MinPos: fighting (evasive))
            act_name = getattr(spec, "skill_name", None) or self._extract_action_name(cmd)
            spec_min_pos = getattr(spec, "min_pos", None)
            spec_req_style = getattr(spec, "required_style", None)
            if (spec_min_pos is None or spec_req_style is None) and act_name:
                try:
                    cs_meta = self.db.get_character_skill_record(
                        st_now.get("char_name"),
                        st_now.get("class_name"),
                        act_name,
                    )
                    if cs_meta:
                        if spec_min_pos is None:
                            spec_min_pos = cs_meta.get("min_pos")
                        if spec_req_style is None:
                            spec_req_style = cs_meta.get("required_style")
                except Exception:
                    pass
            if spec_min_pos and hasattr(self.db, "is_position_compatible"):
                cur_pos = st_now.get("position")
                if not self.db.is_position_compatible(cur_pos, spec_min_pos, in_combat=in_combat_now):
                    # Try waking/standing once only if out of combat and resting/sleeping/sitting
                    cur_pos_low = str(cur_pos or "").strip().lower()
                    if (not in_combat_now) and cur_pos_low in ("sleeping", "resting", "sitting"):
                        try:
                            if cur_pos_low == "sleeping":
                                await self.gate.send("wake", cooldown_key="combat:minpos_wake", respect_cooldown=False)
                            await self.gate.send("stand", cooldown_key="combat:minpos_stand", respect_cooldown=False)
                            self.db.update_character_vitals(position="standing")
                            st_now = self.db.get_character_state()
                        except FailedActionError:
                            pass
                    if not self.db.is_position_compatible(st_now.get("position"), spec_min_pos, in_combat=in_combat_now):
                        continue
            if spec_req_style and hasattr(self.db, "is_style_compatible"):
                cur_style_now = st_now.get("combat_style")
                if not self.db.is_style_compatible(cur_style_now, spec_req_style):
                    try:
                        sw_res = await self.set_combat_style(spec_req_style)
                        if sw_res.get("changed"):
                            st_now = self.db.get_character_state()
                    except Exception:
                        pass
                    if not self.db.is_style_compatible(st_now.get("combat_style"), spec_req_style):
                        continue

            # Learned mob immunity / resistance gate
            if act_name and self.db.is_mob_immune_to(
                eff_mob_name,
                act_name,
                help_body=self.db.get_help_topic_body(act_name),
            ):
                continue
            if act_name and act_name.strip().lower() in knowledge_immune_actions:
                continue

            is_blood_gain = any(k in cmd_low for k in ("feed", "absorb", "taedium", "drain", "siphon"))
            if low_bp_mode and spec.resource_cost > 0 and not is_blood_gain:
                continue

            if fight and cd_key in fight.failed_actions:
                continue
            if self.gate.is_on_cooldown(cd_key):
                continue

            if spec.requires_bp_safe and spec.resource_cost > 0 and not is_blood_gain:
                if self.blood is not None:
                    bp_ok, _ = self.blood.can_cast_bp_action(spec.resource_cost)
                else:
                    bp_ok, _ = self.survival.can_spend_bp(spec.resource_cost)
                if not bp_ok:
                    continue

            try:
                res = await self.gate.send(cmd, cooldown_key=cd_key)
            except FailedActionError:
                if fight:
                    fight.failed_actions.add(cd_key)
                continue

            if res.outcome != "ok":
                joined_res = ("\n".join(res.lines or []) + " " + (res.failure_reason or "")).lower()
                # Safe room / no-combat flag
                if any(
                    p in joined_res
                    for p in (
                        "can't do that here",
                        "cannot do that here",
                        "magical force",
                        "powerful force",
                        "not in a safe",
                        "no fighting here",
                        "can't fight here",
                        "cannot fight here",
                    )
                ):
                    if hasattr(self.gate, "clear_cooldown"):
                        self.gate.clear_cooldown(cd_key)
                    rk_safe = st_now.get("room_key")
                    if rk_safe and hasattr(self.db, "flag_room_no_combat"):
                        self.db.flag_room_no_combat(rk_safe, joined_res.strip()[:120])
                    if self.active_fight is not None:
                        self._finalize_fight("interrupted", notes="no_combat_room")
                    self.db.update_character_vitals(in_combat=0)
                    self.db.set_kv("active_hunt_target", None)
                    self.db.set_kv("active_hunt_keyword", None)
                    return {
                        "action": cmd,
                        "outcome": "safe_room_blocked",
                        "reason": "no_combat_room",
                        "lines": res.lines,
                    }

                # Stunned (0 HP) or Incapacitated (<0 HP): do NOT spam combat commands or flee
                if any(
                    p in joined_res
                    for p in ("hurt far too bad", "too stunned to do that")
                ):
                    if self.active_fight is not None:
                        self.active_fight.actions.append(f"PAUSED:{cmd}(stun_or_incap)")
                    return {
                        "action": cmd,
                        "outcome": "incapacitated_or_stunned",
                        "reason": "stunned_or_incapacitated",
                        "lines": res.lines,
                    }

                # Fighting style too demanding for spells -> switch to evasive ONCE and move on safely
                if "fighting style is too demanding" in joined_res:
                    if fight:
                        fight.failed_actions.add(cd_key)
                    try:
                        await self.set_combat_style("evasive")
                    except Exception:
                        pass
                    continue

                # Target absent -> clean up stale room mob list & clear target
                if any(
                    p in joined_res
                    for p in (
                        "aren't here",
                        "they're not here",
                        "nobody here",
                        "kill whom",
                        "do that to whom",
                        "don't see",
                        "do not see",
                    )
                ):
                    if hasattr(self.gate, "clear_cooldown"):
                        self.gate.clear_cooldown(cd_key)
                    rk_miss = st_now.get("room_key")
                    if rk_miss and hasattr(self.db, "record_mob_absent_or_killed"):
                        self.db.record_mob_absent_or_killed(
                            eff_mob_name or target_keyword,
                            rk_miss,
                            reason="absent",
                            area=st_now.get("room_area"),
                            now_utc=self._now_utc(),
                        )
                    if rk_miss and hasattr(self.db, "remove_mob_from_room"):
                        self.db.remove_mob_from_room(
                            rk_miss,
                            mob_name=eff_mob_name,
                            keyword=target_keyword,
                        )
                    if self.active_fight is not None:
                        self._finalize_fight("interrupted", notes="target_not_here")
                    self.db.update_character_vitals(in_combat=0)
                    self.db.set_kv("active_hunt_target", None)
                    self.db.set_kv("active_hunt_keyword", None)
                    return {
                        "action": cmd,
                        "outcome": "target_not_here",
                        "reason": "target_not_here",
                        "lines": res.lines,
                    }

                # Sleeping ("In your dreams...") -> wake, stand, retry same command ONCE
                if "in your dreams" in joined_res:
                    woke_ok = False
                    try:
                        wres = await self.gate.send("wake", cooldown_key="combat:wake", respect_cooldown=False)
                        sres = await self.gate.send("stand", cooldown_key="combat:stand", respect_cooldown=False)
                        woke_ok = (wres.outcome == "ok" and sres.outcome == "ok")
                    except FailedActionError:
                        woke_ok = False
                    if not woke_ok:
                        if fight:
                            fight.failed_actions.add(cd_key)
                        continue
                    if hasattr(self.gate, "clear_cooldown"):
                        self.gate.clear_cooldown(cd_key)
                    elif hasattr(self.gate, "_cooldowns"):
                        self.gate._cooldowns.pop(cd_key, None)
                    try:
                        retry_res = await self.gate.send(cmd, cooldown_key=cd_key, respect_cooldown=False)
                    except FailedActionError:
                        retry_res = None
                    if retry_res is not None and retry_res.outcome == "ok":
                        res = retry_res
                    else:
                        if fight:
                            fight.failed_actions.add(cd_key)
                        continue

                if res.outcome != "ok":
                    # Failed/refused combat command -> mark failed & replace with different action!
                    if fight:
                        fight.failed_actions.add(cd_key)
                        fight.actions.append(f"FAILED:{cmd}({res.failure_reason})")
                    if self.blood is not None and "taedium" in cmd_low:
                        from dod_bot_pkg.blood import COMBAT_REFUSAL_RE

                        if COMBAT_REFUSAL_RE.search(joined_res):
                            self.blood._taedium_refused_in_combat = True
                            self.gate.record_failure(cmd, joined_res, cooldown_key=cd_key)
                    reason_low = (res.failure_reason or "").lower()
                    if any(p in reason_low for p in ("standing", "relaxed", "stand up")):
                        try:
                            await self.gate.send("stand", cooldown_key="combat:stand")
                        except FailedActionError:
                            pass
                    if not any(
                        p in joined_res
                        for p in (
                            "enough mana",
                            "enough blood",
                            "enough bp",
                            "enough psi",
                            "standing",
                            "relaxed",
                            "stand up",
                            "don't know",
                            "haven't learned",
                            "too demanding",
                            "hurt far too bad",
                            "too stunned",
                            "nearly trip",
                        )
                    ):
                        tkey = eff_mob_name.lower().strip()
                        if tkey:
                            self._target_refusal_counts[tkey] = self._target_refusal_counts.get(tkey, 0) + 1
                            if self._target_refusal_counts[tkey] >= 2:
                                if hasattr(self.db, "record_mob_permanent_avoid"):
                                    self.db.record_mob_permanent_avoid(eff_mob_name, joined_res.strip()[:120])
                                self.db.set_kv("active_hunt_target", None)
                                self.db.set_kv("active_hunt_keyword", None)
                                return {
                                    "action": cmd,
                                    "outcome": "target_refused_avoided",
                                    "reason": "repeated_refusal",
                                    "lines": res.lines,
                                }
                    continue

            # Feed lines regardless so immunity/hit/kill/xp updates apply immediately
            self._last_dispatched_cmd = cmd
            if self.active_fight is not None:
                self.active_fight.last_action_cmd = cmd
            saw_terminal = False
            saw_immunity = False
            for line in res.lines:
                evts = self.feed_line(line)
                if any(e.get("kind") in ("combat_kill", "combat_xp", "combat_flee", "death") for e in evts):
                    saw_terminal = True
                if any(e.get("kind") == "mob_immunity" for e in evts):
                    saw_immunity = True

            # Concentration loss / combat lag pacing: do NOT mark action failed!
            conc_lost = bool(getattr(res, "concentration_lost", False))
            lag_hit = bool(getattr(res, "lag_detected", False))
            if conc_lost or lag_hit:
                if lag_hit:
                    self._wait_state_until = self._clock() + 1.0
                if self.active_fight is not None:
                    self.active_fight.actions.append(cmd)
                    self.active_fight.last_action_cmd = cmd
                return {
                    "action": cmd,
                    "outcome": "concentration_lost" if conc_lost else "combat_lag",
                    "concentration_lost": conc_lost,
                    "lag_detected": lag_hit,
                    "lines": res.lines,
                }

            has_non_empty_line = any(strip_ansi(l).strip() for l in (res.lines or []))
            if self.active_fight is None and not saw_terminal and self.last_victory_info is None:
                if not has_non_empty_line:
                    return {"action": cmd, "outcome": "unconfirmed", "reason": "empty_combat_response", "lines": res.lines}
                self._ensure_fight(target_keyword, target_keyword)
            fight = self.active_fight
            if fight is not None:
                fight.actions.append(cmd)
                fight.last_action_cmd = cmd
                if saw_immunity:
                    fight.failed_actions.add(cd_key)
            out_dict: dict[str, Any] = {"action": cmd, "outcome": "ok", "lines": res.lines}
            if saw_immunity:
                out_dict["immune_detected"] = True
            return out_dict

        return {"action": None, "outcome": "no_action_available"}

    # ------------------------------------------------------------------
    # Verified `help style` combat style optimization (%S)
    # ------------------------------------------------------------------
    def get_help_style_text(self) -> Optional[str]:
        body = self.db.get_help_topic_body("style")
        if body:
            return body
        cap = self.db.get_command_capture("help style")
        if cap:
            return cap["plain_text"]
        return None

    def parse_help_style_styles(self, help_text: Optional[str] = None) -> dict[str, dict[str, Any]]:
        """Extract combat styles strictly documented in `help style` (never invented)."""
        txt = help_text if help_text is not None else self.get_help_style_text()
        if not txt:
            return {}
        plain = strip_ansi(txt)
        styles: dict[str, dict[str, Any]] = {}

        # 1. Check Syntax line, e.g., `Syntax: style <standard | defensive | aggressive | evasive | berserk>`
        for m_syn in re.finditer(r"Syntax:\s*style\s+[<\[(]([^>\])]+)[>\])]", plain, re.IGNORECASE):
            raw_opts = m_syn.group(1)
            for tok in re.split(r"[|/, \t]+", raw_opts.strip()):
                name = tok.strip(" .'\"").lower()
                if name and name not in ("style", "none"):
                    styles.setdefault(name, {"name": name, "source": "syntax"})

        # 2. Check explicit style mentions in lines (e.g., `berserk style`, `aggressive:`, etc.)
        for line in plain.splitlines():
            s = line.strip()
            if not s:
                continue
            for m_st in re.finditer(r"\b([a-z]{3,16})\s+style\b", s, re.IGNORECASE):
                cand = m_st.group(1).lower()
                if cand not in ("fighting", "combat", "this", "that", "your", "each", "which", "any", "current"):
                    styles.setdefault(cand, {"name": cand, "source": "body"})
            m_lbl = re.match(r"^([A-Za-z]{4,16})\s*[-:]\s+.+$", s)
            if m_lbl:
                cand = m_lbl.group(1).lower()
                if cand not in ("syntax", "notes", "example", "see", "warning"):
                    styles.setdefault(cand, {"name": cand, "source": "section"})

        return styles

    def get_verified_combat_styles(self) -> list[str]:
        """Return combat styles documented in `help style` and unlocked for the character."""
        parsed = self.parse_help_style_styles()
        if not parsed:
            return []
        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        allowed: list[str] = []
        for style_name in parsed:
            skill_name = f"{style_name} style"
            if cls:
                # Check if class skills table explicitly defines `<style> style`
                row = self.db.conn.execute(
                    """
                    SELECT level FROM skills
                    WHERE LOWER(class) = LOWER(?) AND LOWER(name) = LOWER(?)
                    LIMIT 1
                    """,
                    (cls, skill_name),
                ).fetchone()
                if row is not None and int(row["level"]) > lvl:
                    continue
                # If skill exists in class skills, check that it is unlocked and practised (>0%)
                if row is not None and not self.db.character_has_usable_skill(
                    cls, skill_name, lvl, char_name=st.get("char_name")
                ):
                    continue
            allowed.append(style_name)
        return allowed

    def choose_recommended_combat_style(
        self,
        player_state: Optional[dict[str, Any]] = None,
        *,
        target_mob: Optional[str] = None,
        is_boss: bool = False,
        allow_flee: bool = True,
        tactical_thresholds: Optional[dict[str, Any]] = None,
    ) -> Optional[str]:
        """Pick optimal verified style from `help style` + HP state + tactical overrides."""
        available = self.get_verified_combat_styles()
        if not available:
            return None
        if player_state is not None and player_state.get("hp_cur") is not None and player_state.get("hp_max") is not None:
            hp_max_val = int(player_state["hp_max"])
            hp_pct: Optional[float] = (int(player_state["hp_cur"]) / hp_max_val) if hp_max_val > 0 else None
        else:
            hp_pct = self.current_hp_pct()

        th = tactical_thresholds
        if th is None:
            st = player_state or self.db.get_character_state()
            th = self._resolve_tactical_thresholds(mob_name=target_mob, area=st.get("room_area"))
        th = th or {}
        heal_floor = float(th.get("heal_hp_pct") or 0.55)
        high_caution = bool(th.get("require_full_hp_before_pull")) or float(th.get("flee_hp_pct") or 0.35) >= 0.45

        avail_set = {s.lower() for s in available}
        pref_ad = str(th.get("preferred_style") or "").strip().lower()
        if (hp_pct is not None and hp_pct < max(0.50, heal_floor - 0.05)) or high_caution or not allow_flee:
            if pref_ad in ("evasive", "defensive", "standard") and pref_ad in avail_set:
                return pref_ad
            for pref in ("evasive", "defensive", "standard"):
                if pref in avail_set:
                    return pref
        elif pref_ad and pref_ad in avail_set:
            return pref_ad
        elif is_boss:
            for pref in ("aggressive", "standard", "defensive"):
                if pref in avail_set:
                    return pref
        else:
            for pref in ("aggressive", "standard"):
                if pref in avail_set:
                    return pref
        return available[0]

    async def ensure_style_help_loaded(self) -> dict[str, dict[str, Any]]:
        txt = self.get_help_style_text()
        if not txt:
            try:
                res = await self.gate.send("help style", cooldown_key="combat:help_style")
                if res.outcome == "ok" and res.lines:
                    raw = "\n".join(res.lines)
                    plain = "\n".join(strip_ansi(l) for l in res.lines)
                    self.db.save_command_capture("help style", raw, plain)
                    self.db.upsert_help_topic(
                        primary_keyword="style",
                        min_level=0,
                        aliases=["style"],
                        keywords_raw="style",
                        body_raw_ansi=raw,
                        body_plain=plain,
                    )
                    txt = plain
            except FailedActionError:
                return {}
        return self.parse_help_style_styles(txt)

    async def set_combat_style(
        self, style_name: str, *, cooldown_seconds: float = 10.0
    ) -> dict[str, Any]:
        """Switch combat style ONLY if verified in `help style` and unlocked."""
        desired = style_name.strip().lower()
        await self.ensure_style_help_loaded()
        verified = self.get_verified_combat_styles()
        if desired not in {s.lower() for s in verified}:
            return {
                "changed": False,
                "style": desired,
                "reason": "style_not_verified_or_unlocked",
            }
        st = self.db.get_character_state()
        cur_style = str(st.get("combat_style") or "").strip().lower()
        if cur_style == desired:
            return {"changed": False, "style": desired, "reason": "already_active"}
        cd_key = "combat:style_switch"
        if self.gate.is_on_cooldown(cd_key):
            return {"changed": False, "style": desired, "reason": "style_cooldown"}
        try:
            res = await self.gate.send(f"style {desired}", cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"changed": False, "style": desired, "reason": str(exc)}
        for line in res.lines:
            self.feed_line(line)
        if res.outcome != "ok":
            return {
                "changed": False,
                "style": desired,
                "reason": res.failure_reason or res.outcome,
            }
        self.db.update_character_vitals(combat_style=desired)
        return {"changed": True, "style": desired, "lines": res.lines}

    async def cure_debuffs_if_possible(self) -> dict[str, Any]:
        """Cast unlocked cure spells (cure poison, cure blindness, remove curse) strictly via CommandGate."""
        debuffs = list(self.db.get_kv("active_debuffs", []) or [])
        if not debuffs:
            return {"cured": [], "commands": [], "remaining": []}
        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        res_cur = st.get("resource_cur")
        uses_bp = self.survival.uses_blood_points()
        cured: list[str] = []
        commands: list[str] = []
        for debuff in list(debuffs):
            spell = _CURE_SPELL_MAP.get(str(debuff).strip().lower())
            if not spell:
                continue
            if not self.db.character_has_usable_skill(
                cls, spell, lvl, char_name=st.get("char_name")
            ):
                continue
            cd_key = f"combat:cure:{spell}"
            if self.gate.is_on_cooldown(cd_key):
                continue
            if uses_bp:
                ok_bp, _ = self.survival.can_spend_bp(15)
                if not ok_bp:
                    continue
            elif res_cur is not None and int(res_cur) < 10:
                continue
            cmd = f"cast '{spell}'"
            try:
                res = await self.gate.send(cmd, cooldown_key=cd_key)
            except FailedActionError:
                continue
            for line in res.lines:
                self.feed_line(line)
            if res.outcome == "ok":
                self._clear_debuff(debuff)
                cured.append(debuff)
                commands.append(cmd)
                break  # one spell cast per combat step
        remaining = list(self.db.get_kv("active_debuffs", []) or [])
        return {"cured": cured, "commands": commands, "remaining": remaining}

    # ------------------------------------------------------------------
    # Live `affects` Reconciliation, Ally Rescue & Safe Steal
    # ------------------------------------------------------------------
    def _classify_affect_name(self, name: str) -> tuple[Optional[str], str]:
        """Classify affect into ('debuff'|'buff', canonical_name)."""
        clean = re.sub(r"\s+", " ", name.strip(" '\".!:")).lower()
        if not clean:
            return None, ""
        debuff_aliases = {
            "poison": "poison",
            "blind": "blind",
            "blindness": "blind",
            "curse": "curse",
            "cursed": "curse",
            "weaken": "weaken",
            "faerie fire": "faerie fire",
            "chill touch": "chill touch",
            "plague": "plague",
            "sleep": "sleep",
            "charm person": "charm person",
        }
        for key, canon in debuff_aliases.items():
            if key == clean or key in clean:
                return "debuff", canon
        return "buff", clean

    def parse_affects_output(
        self, lines: list[str], *, reconcile: bool = True
    ) -> dict[str, Any]:
        """Parse live `affects` output and reconcile active_buffs & active_debuffs."""
        st = self.db.get_character_state()
        buffs: list[str] = []
        debuffs: list[str] = []
        unknown_count = 0
        saw_no_affects = False

        for raw in lines:
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            low = clean.lower()

            if any(
                p in low
                for p in (
                    "no affects",
                    "not affected by any spells",
                    "not affected by anything",
                    "you have no affects",
                    "no cantrip or skill affects you",
                )
            ):
                saw_no_affects = True
                continue

            if (
                low.startswith("---")
                or low.startswith("===")
                or re.match(
                    r"^you\s+are\s+affected\s+by(?:\s+the\s+following(?:\s+spells)?)?\s*:?\s*$",
                    low,
                )
                or low in ("affects:", "spells:", "skills:")
            ):
                continue

            m_sp = re.match(
                r"^(?:Spell|Skill|Affect)\s*:\s*['\"]?([^'\":]+?)['\"]?(?:\s+(?:modifies|for|lasting|permanently)\b.*|\s*$)",
                clean,
                re.IGNORECASE,
            )
            if m_sp:
                kind, canon = self._classify_affect_name(m_sp.group(1))
                if kind == "debuff" and canon not in debuffs:
                    debuffs.append(canon)
                elif kind == "buff" and canon not in buffs:
                    buffs.append(canon)
                continue

            m_aff = re.match(r"^(?:You\s+are\s+)?Affected(?:\s+by)?\s*:\s*(.+)$", clean, re.IGNORECASE)
            if m_aff:
                parts = re.split(r"[,;]+|\s{2,}", m_aff.group(1).strip())
                for part in parts:
                    p_clean = part.strip(" .")
                    if not p_clean or p_clean.lower() in ("none", "nothing"):
                        if p_clean.lower() in ("none", "nothing") and not buffs and not debuffs:
                            saw_no_affects = True
                        continue
                    kind, canon = self._classify_affect_name(p_clean)
                    if kind == "debuff" and canon not in debuffs:
                        debuffs.append(canon)
                    elif kind == "buff" and canon not in buffs:
                        buffs.append(canon)
                continue

            # Handle continuation modifier lines (e.g., "Modifies hit roll by +2 for 5 hours")
            if re.match(r"^(?:modifies|duration|for\s+\d+)\b", low):
                continue

            unknown_count += 1
            self.db.log_unknown_line(
                raw_ansi=raw,
                plain_text=clean,
                context_mode="affects",
                room_vnum=st.get("room_vnum"),
                in_combat=bool(st.get("in_combat")),
            )

        if reconcile and (buffs or debuffs or saw_no_affects):
            self.db.set_kv("active_buffs", buffs)
            self.db.set_kv("active_debuffs", debuffs)

        return {
            "buffs": buffs,
            "debuffs": debuffs,
            "no_affects": saw_no_affects,
            "unknown_count": unknown_count,
        }

    async def sync_affects(self, *, force: bool = False) -> dict[str, Any]:
        """Run `affects` (or `affected` on DoD servers) via CommandGate and reconcile active_buffs / active_debuffs."""
        cd_key = "combat:affects_sync"
        if not force and self.gate.is_on_cooldown(cd_key):
            return {"synced": False, "reason": "cooldown"}
        preferred = str(self.db.get_kv("preferred_affects_command") or "").strip().lower()
        if preferred in ("affects", "affected"):
            cmd = preferred
        else:
            has_affected_reg = self.db.conn.execute(
                "SELECT 1 FROM command_registry WHERE LOWER(command_name) = 'affected' LIMIT 1"
            ).fetchone() is not None
            has_affects_reg = self.db.conn.execute(
                "SELECT 1 FROM command_registry WHERE LOWER(command_name) = 'affects' LIMIT 1"
            ).fetchone() is not None
            has_affected_help = self.db.conn.execute(
                "SELECT 1 FROM help_topics WHERE UPPER(primary_keyword) = 'AFFECTED' LIMIT 1"
            ).fetchone() is not None
            has_affects_help = self.db.conn.execute(
                "SELECT 1 FROM help_topics WHERE UPPER(primary_keyword) = 'AFFECTS' LIMIT 1"
            ).fetchone() is not None
            cmd = (
                "affected"
                if ((has_affected_reg or has_affected_help) and not (has_affects_reg or has_affects_help))
                else "affects"
            )

        unknown_tokens = {"huh?", "what?", "invalid command...", "invalid command"}
        try:
            res = await self.gate.send(
                cmd,
                cooldown_key=cd_key,
                respect_cooldown=not force,
            )
            fail_low = str(res.failure_reason or "").strip().lower()
            lines_low = [strip_ansi(l).strip().lower() for l in (res.lines or []) if strip_ansi(l).strip()]
            if cmd == "affects" and (
                fail_low in unknown_tokens
                or (len(lines_low) == 1 and lines_low[0] in unknown_tokens)
            ):
                res = await self.gate.send(
                    "affected",
                    cooldown_key=f"{cd_key}:affected",
                    respect_cooldown=False,
                )
                if res.outcome == "ok":
                    self.db.set_kv("preferred_affects_command", "affected")
            elif cmd == "affects" and res.outcome == "ok":
                self.db.set_kv("preferred_affects_command", "affects")
        except FailedActionError as exc:
            return {"synced": False, "reason": str(exc)}
        if res.outcome != "ok":
            return {"synced": False, "reason": res.failure_reason or res.outcome}
        has_content = any(strip_ansi(l).strip() for l in (res.lines or []))
        if not has_content:
            return {"synced": False, "reason": "empty_affects_output", "buffs": [], "debuffs": [], "no_affects": False, "unknown_count": 0}
        parsed = self.parse_affects_output(res.lines or [], reconcile=True)
        if not (parsed["buffs"] or parsed["debuffs"] or parsed["no_affects"]):
            return {"synced": False, "reason": "unrecognized_affects_output", **parsed}
        return {"synced": True, **parsed}

    async def _ensure_skill_help_verified(self, skill_name: str) -> bool:
        body = self.db.get_help_topic_body(skill_name)
        if body is None:
            cap = self.db.get_command_capture(f"help {skill_name}")
            if cap:
                body = cap.get("plain_text")
        if body is None and not self.gate.is_on_cooldown(f"combat:help:{skill_name.lower()}"):
            try:
                res = await self.gate.send(
                    f"help {skill_name}",
                    cooldown_key=f"combat:help:{skill_name.lower()}",
                )
                if res.outcome == "ok" and res.lines:
                    raw = "\n".join(res.lines)
                    plain = "\n".join(strip_ansi(l) for l in res.lines)
                    if plain.strip() and "no help on that word" not in plain.lower():
                        self.db.save_command_capture(f"help {skill_name}", raw, plain)
                        self.db.upsert_help_topic(
                            primary_keyword=skill_name.upper(),
                            min_level=0,
                            aliases=[skill_name.upper()],
                            keywords_raw=skill_name.upper(),
                            body_raw_ansi=raw,
                            body_plain=plain,
                        )
                        body = plain
            except FailedActionError:
                pass
        return bool(body and body.strip() and "no help on that word" not in body.lower())

    async def try_rescue_trusted_ally(
        self,
        *,
        ally_name: Optional[str] = None,
        trusted_players: Optional[Any] = None,
        recent_lines: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Rescue ONLY a trusted followed/grouped player; NEVER rescue mobs."""
        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        if not cls or not self.db.character_has_usable_skill(
            cls, "rescue", lvl, char_name=st.get("char_name")
        ):
            return {"attempted": False, "rescued": False, "reason": "rescue_not_unlocked"}

        trusted_set = set(self.trusted_players)
        if trusted_players is not None:
            trusted_set |= {str(p).strip().lower() for p in trusted_players if str(p).strip()}
        following = str(self.db.get_kv("following_player") or "").strip().lower()
        if not trusted_set:
            return {"attempted": False, "rescued": False, "reason": "no_trusted_players"}

        candidate: Optional[str] = None
        if ally_name and ally_name.strip():
            cand_low = ally_name.strip().lower()
            if cand_low not in trusted_set:
                return {"attempted": False, "rescued": False, "reason": "untrusted_target"}
            candidate = cand_low
        else:
            lines_to_scan = list(recent_lines or self._recent_fight_lines[-15:])
            for raw in reversed(lines_to_scan):
                low = strip_ansi(raw).lower()
                for tp in sorted(trusted_set):
                    if following and tp != following and tp not in low:
                        continue
                    if re.search(
                        rf"\b{re.escape(tp)}\b.*(?:in\s+trouble|wishes\s+to\s+be\s+rescued|is\s+bleeding|screams|awful|pretty\s+hurt)"
                        rf"|(?:hits|strikes|slashes|bites|claws|mauls|attacks)\s+{re.escape(tp)}\b",
                        low,
                    ):
                        candidate = tp
                        break
                if candidate:
                    break

        if not candidate:
            return {"attempted": False, "rescued": False, "reason": "no_trusted_ally_in_need"}

        # Never rescue a mob matching active fight enemy
        if self.active_fight and candidate in self.active_fight.mob_name.lower().split():
            return {"attempted": False, "rescued": False, "reason": "target_is_mob"}

        if not await self._ensure_skill_help_verified("rescue"):
            return {"attempted": False, "rescued": False, "reason": "help_rescue_unverified"}

        cd_key = f"combat:rescue:{candidate}"
        if self.gate.is_on_cooldown(cd_key):
            return {"attempted": False, "rescued": False, "reason": "cooldown"}

        cmd = f"rescue {candidate}"
        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"attempted": True, "rescued": False, "command": cmd, "ally": candidate, "reason": str(exc)}
        for line in res.lines:
            self.feed_line(line)
        joined_rescue = " ".join(strip_ansi(l).strip().lower() for l in (res.lines or []) if strip_ansi(l).strip())
        rescued_ok = (
            res.outcome == "ok"
            and bool(joined_rescue)
            and not any(
                tok in joined_rescue
                for tok in ("fail", "don't need", "do not need", "aren't", "nobody here", "can't", "cannot")
            )
        )
        return {
            "attempted": True,
            "rescued": rescued_ok,
            "command": cmd,
            "ally": candidate,
            "lines": res.lines,
        }

    async def try_steal_from_mob(
        self,
        target_keyword: str,
        *,
        mob_name: Optional[str] = None,
        item_keyword: str = "coins",
        is_player: bool = False,
        mob_alignment: Optional[str] = None,
    ) -> dict[str, Any]:
        """Execute verified `steal <item/coins> <mob>` ONLY out of combat and on safe targets."""
        st = self.db.get_character_state()
        if bool(st.get("in_combat")) or self.active_fight is not None:
            return {"attempted": False, "stolen": False, "reason": "in_combat"}
        if is_player:
            return {"attempted": False, "stolen": False, "reason": "never_steal_from_player"}
        eff_name = (mob_name or target_keyword or "").strip()
        if not eff_name:
            return {"attempted": False, "stolen": False, "reason": "missing_target"}
        if self.knat_survey is not None and self.knat_survey.is_guard_mob(eff_name):
            if not self.knat_survey.can_attack_guard()[0]:
                return {"attempted": False, "stolen": False, "reason": "guard_blocked"}
        if self.ladder is not None and self.ladder.is_roaming_aggro_mob(eff_name):
            return {"attempted": False, "stolen": False, "reason": "roaming_aggro_avoided"}
        if not self.is_mob_alignment_safe(mob_alignment):
            return {"attempted": False, "stolen": False, "reason": "alignment_unsafe"}

        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        if not cls or not self.db.character_has_usable_skill(
            cls, "steal", lvl, char_name=st.get("char_name")
        ):
            return {"attempted": False, "stolen": False, "reason": "steal_not_unlocked"}
        if not await self._ensure_skill_help_verified("steal"):
            return {"attempted": False, "stolen": False, "reason": "help_steal_unverified"}

        cmd = f"steal {item_keyword.strip()} {target_keyword.strip()}"
        cd_key = f"combat:steal:{target_keyword.strip().lower()}"
        if self.gate.is_on_cooldown(cd_key):
            return {"attempted": False, "stolen": False, "reason": "cooldown"}
        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return {"attempted": True, "stolen": False, "command": cmd, "reason": str(exc)}
        for line in res.lines:
            self.feed_line(line)
        joined_steal = " ".join(strip_ansi(l).strip().lower() for l in (res.lines or []) if strip_ansi(l).strip())
        stolen_ok = (
            res.outcome == "ok"
            and bool(joined_steal)
            and not any(
                tok in joined_steal
                for tok in ("oops", "caught", "nothing", "don't see", "can't", "cannot", "failed", "wouldn't like")
            )
        )
        return {
            "attempted": True,
            "stolen": stolen_ok,
            "command": cmd,
            "lines": res.lines,
            "failure_reason": res.failure_reason,
        }

    # ------------------------------------------------------------------
    # Item 6: Repeat-Kill XP Penalty & Alignment-Safe Variety Cycle
    # ------------------------------------------------------------------
    def detect_xp_penalty(self, mob_name: str, xp_gained: int) -> tuple[bool, float]:
        """Check if xp_gained dropped well below historical `mob_xp_baselines`."""
        row = self.db.conn.execute(
            "SELECT avg_xp, samples FROM mob_xp_baselines WHERE mob_name = ?",
            (mob_name,),
        ).fetchone()
        if not row or int(row["samples"]) < self.config.xp_baseline_min_samples:
            return False, float(xp_gained)
        baseline = float(row["avg_xp"])
        if baseline <= 0:
            return False, baseline
        penalized = float(xp_gained) < (baseline * self.config.xp_penalty_ratio)
        return penalized, baseline

    def is_mob_alignment_safe(self, mob_alignment: Optional[str]) -> bool:
        """Rule 3: Avoid killing mobs that would push character alignment outside race/class bounds or Cartobot soft/max caps."""
        ok_now, _ = self.survival.check_alignment_in_range()
        if not ok_now:
            return False
        if hasattr(self.survival, "check_alignment_drift_safety"):
            ok_drift, _ = self.survival.check_alignment_drift_safety(mob_alignment=mob_alignment)
            if not ok_drift:
                return False
        if not mob_alignment:
            return True

        st = self.db.get_character_state()
        for scope_type, scope_name in (("class", st.get("class_name")), ("race", st.get("race"))):
            if not scope_name:
                continue
            rule = self.db.conn.execute(
                """
                SELECT min_align, max_align FROM alignment_rules
                WHERE scope_type = ? AND LOWER(scope_name) = LOWER(?)
                """,
                (scope_type, scope_name),
            ).fetchone()
            if not rule:
                continue
            lo, hi = rule["min_align"], rule["max_align"]
            mob_low = mob_alignment.lower()
            # Killing good mobs lowers alignment; killing evil mobs raises alignment
            if lo is not None and int(lo) >= 0 and any(w in mob_low for w in ("good", "angelic", "saintly")):
                return False
            if hi is not None and int(hi) <= 0 and any(w in mob_low for w in ("evil", "satanic", "demonic", "wicked")):
                return False
        return True

    def _effective_variety_kill_target(self) -> int:
        learned = self.db.get_kv("variety_cycle_learned_kills")
        if isinstance(learned, int) and learned >= 10:
            return learned
        return self.config.variety_kill_target

    async def run_variety_cycle(
        self,
        *,
        target_mob: str,
        baseline_xp: float,
        trigger_xp: int,
        candidate_easy_mobs: list[dict[str, Any]],
        retest_target_fn: Optional[Callable[[], Awaitable[int]]] = None,
    ) -> dict[str, Any]:
        """Hunt ~25 alignment-safe easy mobs to reset repeat-kill XP penalty, then re-test main target."""
        kill_goal = self._effective_variety_kill_target()
        safe_candidates = [
            m for m in candidate_easy_mobs
            if m.get("name", "").lower() != target_mob.lower()
            and self.is_mob_alignment_safe(m.get("mob_alignment"))
        ]
        if not safe_candidates:
            self.db.record_variety_cycle(
                target_mob=target_mob,
                baseline_xp=baseline_xp,
                trigger_xp=trigger_xp,
                mobs_killed_count=0,
                easy_mobs=[],
                post_test_xp=None,
                xp_recovered=False,
                notes="No alignment-safe easy mobs available.",
            )
            return {"ran": False, "killed": 0, "xp_recovered": False}

        killed_names: list[str] = []
        idx = 0
        consecutive_failures = 0
        max_attempts = max(kill_goal * 3, len(safe_candidates) * 4)
        while len(killed_names) < kill_goal and idx < max_attempts:
            mob = safe_candidates[idx % len(safe_candidates)]
            idx += 1
            kw = mob.get("keyword") or self._keyword_from_mob(mob["name"])
            cd_key = f"variety:kill:{kw}:{idx}"
            try:
                res = await self.gate.send(f"kill {kw}", cooldown_key=cd_key)
            except FailedActionError:
                consecutive_failures += 1
                if consecutive_failures >= len(safe_candidates):
                    break
                continue

            if res.outcome != "ok":
                consecutive_failures += 1
                if consecutive_failures >= len(safe_candidates):
                    break
                continue

            saw_kill = False
            for line in res.lines:
                evts = self.feed_line(line)
                if any(e.get("kind") in ("combat_kill", "combat_xp") for e in evts):
                    saw_kill = True
            joined_v = " ".join(strip_ansi(l).strip().lower() for l in (res.lines or []) if strip_ansi(l).strip())
            if saw_kill or "is dead" in joined_v or "receive " in joined_v and "experience" in joined_v:
                consecutive_failures = 0
                killed_names.append(mob["name"])
            else:
                consecutive_failures += 1
                if consecutive_failures >= max(3, len(safe_candidates)):
                    break

        post_xp: Optional[int] = None
        if retest_target_fn is not None:
            post_xp = await retest_target_fn()
        else:
            kw = self._keyword_from_mob(target_mob)
            try:
                rres = await self.gate.send(f"kill {kw}", cooldown_key="variety:retest")
                for line in rres.lines:
                    for item in self.feed_line(line):
                        if item.get("kind") == "combat_xp":
                            post_xp = int(item["xp"])
            except FailedActionError:
                pass

        recovered = bool(
            post_xp is not None
            and (
                post_xp >= baseline_xp * self.config.xp_penalty_ratio
                or post_xp > trigger_xp * 1.25
            )
        )
        # Adapt target count from results: if 25 didn't recover, step up; if recovered cleanly, keep 25
        if recovered:
            self.db.set_kv("variety_cycle_learned_kills", len(killed_names))
        else:
            self.db.set_kv("variety_cycle_learned_kills", min(40, kill_goal + 5))

        self.db.record_variety_cycle(
            target_mob=target_mob,
            baseline_xp=baseline_xp,
            trigger_xp=trigger_xp,
            mobs_killed_count=len(killed_names),
            easy_mobs=list(dict.fromkeys(killed_names)),
            post_test_xp=post_xp,
            xp_recovered=recovered,
            notes=f"Killed {len(killed_names)}/{kill_goal} safe mobs; post_xp={post_xp}",
        )
        return {
            "ran": True,
            "killed": len(killed_names),
            "post_test_xp": post_xp,
            "xp_recovered": recovered,
        }

    # ------------------------------------------------------------------
    # Replay helper for full combat logs
    # ------------------------------------------------------------------
    def replay_lines(
        self,
        lines: list[str],
        *,
        observation_source: str = "replay",
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        prev_src = self._active_observation_source
        self._active_observation_source = (
            str(observation_source or "replay").strip().lower() or "replay"
        )
        try:
            for raw in lines:
                results.extend(self.feed_line(raw))
        finally:
            self._active_observation_source = prev_src
        return results
