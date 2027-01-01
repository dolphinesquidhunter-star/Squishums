"""Target Selection, Mob Routing & NPC Instruction Parsing (Python 3.10+ stdlib only).

Part 1 of Active-Play Upgrade:
- HuntingManager.pick_target(player_state) inspects mobs in the current room,
  excludes shopkeepers, guards, quest givers, roaming_aggro, unready bosses,
  and far-stronger mobs, ranks by XP/min from kill_history, confirms keyword
  via `consider` (through CommandGate), and writes `active_hunt_target` KV.
- When current room has no valid mobs, routes toward rooms/areas with known
  safe mobs (preferring the western wing in Hobgoblin Keep and never entering
  the Ankheg / eastern danger wing below threshold level).
- Parses NPC instructions containing quoted phrases or `"say <phrase>"`,
  persists them to `npc_instructions`, and executes them only in starter flow
  or for verified quest clerks.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.db import BotDatabase, clean_mob_presence_name, normalize_mob_identity
from dod_bot_pkg.mapper import CLERK_MOB_RE, find_shortest_path, parse_look_block, parse_where_area
from dod_bot_pkg.parser import MOB_GREETING_RE, is_non_mob_entity, strip_ansi

logger = logging.getLogger("dod_hunting")

MAX_EXPLORATION_BONUS = 120.0

EXCLUDED_NPC_ROLE_RE = re.compile(
    r"\b(?:shopkeepers?|merchant|grocer|armourer|armorer|weaponsmith|blacksmith|"
    r"vendor|barkeep|innkeeper|bartender|tanner|jeweler|apothecary|healers?|"
    r"provisioner|bookseller|lamplighter|outfitter|scribe|town\s+elder|city\s+clerk|"
    r"bouncer|drarec|brilath|nestor|laris|gwiadith|elder\s+lara|avatar\s+of\s+hilorex|"
    r"guildmasters?|guild\s+masters?|skills?\s+masters?|trainer|adept|gurg|hilorex|oleidon|"
    r"bankers?|postmaster|postman)\b",
    re.IGNORECASE,
)

FAR_STRONGER_CONSIDER_RE = re.compile(
    r"\b(?:far stronger|kill you|would annihilate|annihilate you|suicide|"
    r"you are no match|built like a fortress|out of your league|death awaits|"
    r"madness|much stronger than you|certain death)\b",
    re.IGNORECASE,
)

PRESENCE_SUFFIX_RE = re.compile(
    r"\s+(?:is\s+sneaking\s+around\s+here|is\s+standing\s+here|is\s+resting\s+here|"
    r"is\s+sleeping\s+here|is\s+sitting\s+here|is\s+waiting\s+here|waits\s+here|"
    r"is\s+hovering\s+here|stands\s+proudly\s+before\s+you|"
    r"is\s+ready\s+to\s+attack|is\s+forging\s+weapons(?:\s+and\s+armor)?|"
    r"wanders\s+around\s+here|hops\s+around\s+here|floats\s+here|"
    r"hovers\s+here|stands\s+here|is\s+here(?:\s+forging\s+weapons)?)\b.*$",
    re.IGNORECASE,
)

NPC_SPEECH_LINE_RE = re.compile(
    r"^(?P<npc>[A-Za-z][A-Za-z0-9' -]{1,42}?)\s+"
    r"(?P<verb>says?(?:\s+to\s+(?:you|[A-Za-z]+))?|tells?\s+you|whispers?(?:\s+to\s+you)?|asks?(?:\s+you)?)"
    r"[,:]?\s*(?P<body>.+)$",
    re.IGNORECASE,
)

SAY_PHRASE_RE = re.compile(
    r"\b(?:say|saying|speak|utter|repeat|type)\s+"
    r"(?:['\"]([^'\"]{2,100})['\"]|([A-Za-z0-9][A-Za-z0-9' -]{1,80}?)"
    r"(?=\s+(?:to\s+me|if\s+you|when\s+you|for\s+a|for\s+work|to\s+begin|to\s+receive|to\s+get|and\s+i)\b|[.!?\n,;\"']|$))",
    re.IGNORECASE,
)

ARTICLE_STOPWORDS = frozenset({"a", "an", "the", "some", "of", "in", "on", "at", "with"})


def clean_mob_name_from_presence(raw_line: str) -> str:
    """Convert a room mob presence line into a clean mob name."""
    plain = strip_ansi(raw_line).strip()
    if not plain:
        return ""
    # Strip trailing SMAUG flags like (Red Aura), (Invis), (White Aura)
    plain = re.sub(r"^\((?:Red Aura|Blue Aura|White Aura|Invis|Hidden|Glowing|Humming)\)\s*", "", plain, flags=re.IGNORECASE)
    cleaned = PRESENCE_SUFFIX_RE.sub("", plain).strip(" .")
    return cleaned


def derive_mob_keywords(mob_name: str, max_candidates: int = 5) -> list[str]:
    """Return ordered targeting keywords for a mob (noun/last token first)."""
    clean = clean_mob_name_from_presence(mob_name) or strip_ansi(mob_name).strip()
    tokens = [
        t.strip(".,!?:;'\"()").lower()
        for t in clean.split()
        if t.strip(".,!?:;'\"()").lower() not in ARTICLE_STOPWORDS
    ]
    tokens = [t for t in tokens if t]
    if not tokens:
        return ["mob"]
    ordered: list[str] = []
    seen: set[str] = set()
    for tok in reversed(tokens):
        if tok not in seen:
            seen.add(tok)
            ordered.append(tok)
    return ordered[: max(1, int(max_candidates))]


def is_gurg_arrival_greeting(line: str) -> bool:
    low = strip_ansi(line).strip().lower()
    return (
        "gurg looks up from his work" in low
        or "let me know if need" in low
        or "only take what need" in low
        or "a huge cyclopean blacksmith is here" in low
    )


def parse_npc_instruction_line(
    text: str,
    *,
    context: str = "general",
) -> Optional[dict[str, str]]:
    """Extract NPC speaker and instruction phrase from quoted or 'say <phrase>' NPC dialogue."""
    clean = strip_ansi(text or "").strip()
    if not clean or is_gurg_arrival_greeting(clean) or MOB_GREETING_RE.match(clean):
        return None

    m_line = NPC_SPEECH_LINE_RE.match(clean)
    npc = m_line.group("npc").strip() if m_line else "unknown"
    if npc.lower() == "you":
        return None

    body = m_line.group("body").strip() if m_line else clean
    verb = m_line.group("verb").strip().lower() if m_line else ""

    outer_wrapped = False
    inner = body
    if len(body) >= 2 and (
        (body[0] == "'" and body[-1] == "'")
        or (body[0] == '"' and body[-1] == '"')
    ):
        outer_wrapped = True
        inner = body[1:-1].strip()

    phrase: Optional[str] = None

    # 1. Explicit cue: say "foo" / say 'foo' / say foo
    m_say = SAY_PHRASE_RE.search(inner)
    if m_say:
        cand = (m_say.group(1) or m_say.group(2) or "").strip().strip(".,!?")
        if cand.lower().startswith("say "):
            cand = cand[4:].strip()
        if len(cand) >= 2:
            phrase = cand

    # 2. Inner nested quotes inside speech body
    if phrase is None:
        for pat in (r'"([^"]{2,100})"', r"'([^']{2,100})'"):
            m_q = re.search(pat, inner)
            if m_q:
                cand = m_q.group(1).strip().strip(".,!?")
                if cand.lower().startswith("say "):
                    cand = cand[4:].strip()
                if len(cand) >= 2:
                    phrase = cand
                    break

    # 3. Direct quoted phrase in non-wrapped text or tells you "..." or starter flow
    if phrase is None and not outer_wrapped:
        for pat in (r'"([^"]{2,100})"', r"'([^']{2,100})'"):
            m_q = re.search(pat, body)
            if m_q:
                cand = m_q.group(1).strip().strip(".,!?")
                if cand.lower().startswith("say "):
                    cand = cand[4:].strip()
                if len(cand) >= 2:
                    phrase = cand
                    break

    if phrase is None and outer_wrapped and (
        context in ("starter_flow", "quest_clerk") or "tell" in verb
    ):
        # Accept concise quoted instruction inside tells / starter-flow NPC reply
        cand = inner.strip().strip(".,!?")
        words = cand.split()
        if 1 <= len(words) <= 8 and not cand.lower().startswith(
            ("hello", "welcome", "greetings", "sorry", "come back", "no ")
        ):
            if cand.lower().startswith("say "):
                cand = cand[4:].strip()
            if len(cand) >= 2:
                phrase = cand

    if not phrase:
        return None
    return {"npc": npc, "phrase": phrase, "text": clean}


def record_npc_instruction_from_line(
    db: BotDatabase,
    line: str,
    *,
    context: str = "general",
) -> Optional[dict[str, Any]]:
    """Parse an incoming line for an NPC instruction and record it in SQLite."""
    parsed = parse_npc_instruction_line(line, context=context)
    if parsed is None:
        return None
    auto_exec_context = context in ("starter_flow", "quest_clerk")
    row_id = db.upsert_npc_instruction(
        npc=parsed["npc"],
        text=parsed["text"],
        phrase=parsed["phrase"],
        context=context,
        used=False,
        outcome=None if auto_exec_context else "recorded_only",
    )
    return {"id": row_id, **parsed, "context": context, "auto_execute": auto_exec_context}


class HuntingManager:
    """Chooses optimal safe targets in-room or routes toward known safe mob rooms."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        *,
        bosses: Optional[Any] = None,
        combat: Optional[Any] = None,
        skills: Optional[Any] = None,
        ladder: Optional[Any] = None,
        knat_survey: Optional[Any] = None,
        lessons: Optional[Any] = None,
        area_readiness: Optional[Any] = None,
        learning: Optional[Any] = None,
        catalogue: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        ankheg_min_level: int = 25,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self.bosses = bosses
        self.combat = combat
        self.skills = skills
        self.ladder = ladder
        self.knat_survey = knat_survey
        self.lessons = lessons
        self.area_readiness = area_readiness
        self.learning = learning
        self.catalogue = catalogue
        self.knowledge = knowledge
        self.world_intel = world_intel
        self.ankheg_min_level = int(ankheg_min_level)
        if wall_clock is not None:
            self._wall_clock = wall_clock
        elif bosses is not None and callable(getattr(bosses, "_now_utc", None)):
            self._wall_clock = bosses._now_utc
        elif bosses is not None and callable(getattr(bosses, "_wall_clock", None)):
            self._wall_clock = bosses._wall_clock
        else:
            self._wall_clock = time.time
        # (area_low, room_key, mob_event_epoch, ts, cached_rows)
        self._last_where_snapshot: Optional[tuple[str, str, int, float, list[dict[str, str]]]] = None
        self._where_same_room_ttl_sec: float = 45.0
        self._where_same_area_ttl_sec: float = 15.0
        self.integration: Optional[Any] = None

    def reset_transient_state(self) -> None:
        """Reset transient per-character/session caches on session switch."""
        self._last_where_snapshot = None

    def _now_utc(self) -> float:
        return float(self._wall_clock())

    def _is_shopkeeper_name(self, mob_name: str) -> bool:
        low = mob_name.strip().lower()
        if EXCLUDED_NPC_ROLE_RE.search(low):
            return True
        shop_rows = self.db.conn.execute(
            "SELECT shopkeeper FROM shops WHERE shopkeeper IS NOT NULL"
        ).fetchall()
        for r in shop_rows:
            sname = str(r["shopkeeper"] or "").strip().lower()
            if sname and (sname in low or low in sname):
                return True
        knat_rows = self.db.conn.execute(
            "SELECT name, role FROM knat_entities WHERE role IN ('shopkeeper', 'banker', 'blacksmith', 'healer', 'trainer')"
        ).fetchall()
        for r in knat_rows:
            kname = str(r["name"] or "").strip().lower()
            if kname and (kname in low or low in kname):
                return True
        return False

    def _is_quest_giver_name(self, mob_name: str) -> bool:
        low = mob_name.strip().lower()
        if CLERK_MOB_RE.search(low) or "hilorex" in low:
            return True
        for g in self.db.get_quest_givers():
            gname = str(g.get("mob_name") or "").strip().lower()
            if gname and (gname in low or low in gname):
                return True
        return False

    def _is_guard_name(self, mob_name: str) -> bool:
        if self.knat_survey is not None:
            if self.knat_survey.is_guard_mob(mob_name):
                can_atk, _ = self.knat_survey.can_attack_guard()
                return not can_atk
        low = mob_name.strip().lower()
        return bool(re.search(r"\b(?:cityguards?|town guards?|guards?|sentinels?|watchm[ae]n)\b", low))

    def _is_known_player_name(self, mob_name: str) -> bool:
        online = self.db.get_kv("online_players")
        if not isinstance(online, (list, dict)):
            return False
        names = online.keys() if isinstance(online, dict) else online
        low = mob_name.strip().lower()
        first = low.split()[0] if low else ""
        norm_set = {str(n).strip().lower() for n in names if str(n).strip()}
        return bool(low in norm_set or (first and first in norm_set and len(low.split()) <= 2))

    def is_excluded_mob(
        self,
        mob_name: str,
        player_state: dict[str, Any],
        *,
        room_key: Optional[str] = None,
    ) -> tuple[bool, str]:
        clean = clean_mob_name_from_presence(mob_name)
        if not clean:
            return True, "empty_name"
        low = clean.lower()

        lvl = int(player_state.get("level") or 1)
        rk = room_key or player_state.get("room_key")

        if rk and hasattr(self.db, "is_room_no_combat") and self.db.is_room_no_combat(rk):
            return True, "no_combat_room"
        if any(tok in low for tok in ("traveling merchant", "wandering merchant", "peddler")):
            return True, "harmless_merchant"
        if self._is_shopkeeper_name(clean):
            return True, "shopkeeper_or_service_npc"
        if self._is_quest_giver_name(clean):
            return True, "quest_giver"
        if self._is_guard_name(clean):
            return True, "guard_hunting_disabled"
        if self._is_known_player_name(clean) or is_non_mob_entity(clean) or is_non_mob_entity(mob_name):
            return True, "non_mob_or_player_entity"
        if self.ladder is not None and self.ladder.is_roaming_aggro_mob(clean):
            return True, "roaming_aggro"
        if self.db.match_roaming_aggro(clean) is not None:
            return True, "roaming_aggro"
        if hasattr(self.db, "is_mob_permanently_avoided") and self.db.is_mob_permanently_avoided(clean):
            return True, "permanent_avoid"
        if hasattr(self.db, "is_mob_flee_avoided") and self.db.is_mob_flee_avoided(clean, lvl):
            return True, "fled_previously_wait_level_up"
        rotation_filler = self._is_cartobot_rotation_filler(clean, player_state)
        if self.is_mob_zero_xp(clean, lvl) and not rotation_filler:
            return True, "zero_xp_mob"
        if self.is_mob_killtrack_exhausted(clean) and not rotation_filler:
            return True, "killtrack_repeat_exhausted"

        if "ankheg" in low:
            if self.bosses is not None and hasattr(self.bosses, "can_farm_ankheg"):
                ok_farm, farm_why = self.bosses.can_farm_ankheg(player_state)
                if not ok_farm:
                    return True, f"ankheg_excluded:{farm_why}"
            elif lvl < self.ankheg_min_level:
                return True, "ankheg_below_min_level"

        # Check saved consider rating / level
        bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip()
        mob_row = self.db.conn.execute(
            "SELECT * FROM mobs WHERE LOWER(name) IN (LOWER(?), LOWER(?)) LIMIT 1",
            (clean, bare),
        ).fetchone()
        if mob_row:
            if mob_row["aggro"] and self.db.match_roaming_aggro(clean) is not None:
                return True, "roaming_aggro"
            ctext = str(mob_row["consider_text"] or "")
            if ctext:
                if FAR_STRONGER_CONSIDER_RE.search(ctext):
                    return True, "consider_far_stronger"
                eval_fn = (
                    self.bosses.evaluate_consider
                    if (self.bosses is not None and hasattr(self.bosses, "evaluate_consider"))
                    else None
                )
                if eval_fn is not None:
                    _, _, far_s, _ = eval_fn(ctext)
                    if far_s:
                        return True, "consider_far_stronger"
            mlvl = mob_row["mob_level"]
            if mlvl is not None and int(mlvl) >= lvl + 4:
                return True, f"mob_level_{mlvl}_too_high_for_{lvl}"
        if self.combat is not None and hasattr(self.combat, "is_mob_alignment_safe"):
            if not self.combat.is_mob_alignment_safe(mob_row["mob_alignment"] if mob_row else None):
                return True, "alignment_unsafe"

        # Check corroborated empirical knowledge hazard guidance
        if self.knowledge is not None:
            try:
                g = self.knowledge.get_effective_guidance(
                    clean or mob_name,
                    domain="combat_encounter",
                    class_name=player_state.get("class_name"),
                    level=lvl,
                )
                if g.get("avoid_mob"):
                    return True, f"knowledge_empirical_danger:{g.get('avoid_reason') or 'empirical_hazard'}"
            except Exception:
                pass

        # Check empirically validated discovery_facts (never untested help claims or player_supplied)
        if self.world_intel is not None and hasattr(self.world_intel, "get_verified_discovery_fact"):
            try:
                for df_field in ("dangerous", "avoid"):
                    df = self.world_intel.get_verified_discovery_fact("mob", clean or mob_name, df_field)
                    if (
                        df
                        and df.get("status") in ("validated", "context-dependent")
                        and df.get("provenance") != "player_supplied"
                    ):
                        val = json.loads(df.get("fact_value_json") or "false")
                        if val:
                            return True, f"discovery_verified_danger:{df_field}"
            except Exception:
                pass

        # Check Keep ladder & Boss readiness
        if self.bosses is not None:
            if ("gorstal" in low or "yigos" in low) and hasattr(self.bosses, "can_attempt_keep_mob"):
                chk_keep = self.bosses.can_attempt_keep_mob(
                    clean, target_room_key=rk, respect_readiness=True
                )
                if not chk_keep.get("allowed"):
                    return True, f"keep_gate:{chk_keep.get('reason')}"
            danger = self.bosses.compute_mob_danger(
                bare or clean, area=player_state.get("room_area"), room_key=rk
            )
            if danger.far_stronger:
                return True, "boss_engine_far_stronger"
            if (
                danger.historical_kill_level is not None
                and int(danger.historical_kill_level) >= lvl + 4
            ):
                return True, f"historical_kill_level_{danger.historical_kill_level}_too_high_for_{lvl}"
            if danger.is_boss_or_hard:
                rd = self.bosses.check_readiness(bare or clean, target_room_key=rk)
                if not rd.get("ready"):
                    return True, f"boss_not_ready:{','.join(rd.get('failed_checks') or [])}"

        # Check learned avoidance lessons
        if self.lessons is not None and hasattr(self.lessons, "should_avoid"):
            ctx = self.lessons.build_context_key(
                task_type="hunting",
                player_state=player_state,
                room_or_step=str(rk or ""),
            )
            avoid, avoid_why = self.lessons.should_avoid(ctx, f"hunt:{low}")
            if avoid:
                return True, f"lesson_avoided:{avoid_why}"

        return False, "safe"

    def evaluate_mob_value(
        self,
        mob_name: str,
        player_state: Optional[dict[str, Any]] = None,
        *,
        room_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Rank a mob using measured XP/min, encounter duration, survival probability,
        confidence, and a bounded exploration bonus (never bypassing safety).
        """
        clean = clean_mob_name_from_presence(mob_name)
        bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip()

        safety_excluded = False
        exclusion_reason: Optional[str] = None
        if player_state is not None:
            safety_excluded, why = self.is_excluded_mob(
                mob_name, player_state, room_key=room_key
            )
            if safety_excluded:
                exclusion_reason = why

        st = player_state if player_state is not None else self.db.get_character_state()
        st_lvl_raw = st.get("level")
        st_lvl = int(st_lvl_raw) if (st_lvl_raw is not None and int(st_lvl_raw) > 0) else None
        gear_score = self.db.get_gear_metrics().get("gear_score")

        profile = self.db.get_mob_combat_profile(
            clean or mob_name,
            player_level=st_lvl,
            gear_score=gear_score,
            now_utc=self._wall_clock(),
        )
        has_encounters = bool(profile.get("has_encounter_records"))
        comp = profile["comparable"]

        kh_rows = self.db.conn.execute(
            """
            SELECT xp_gained, time_to_kill_sec FROM kill_history
            WHERE LOWER(mob_name) IN (LOWER(?), LOWER(?))
            ORDER BY id DESC LIMIT 20
            """,
            (clean, bare),
        ).fetchall()

        xp_source = "untested"
        measured_xp_per_min: Optional[float] = None
        estimated_xp_per_min: Optional[float] = None
        avg_duration_sec: Optional[float] = (
            float(comp["avg_duration_sec"])
            if (has_encounters and comp.get("avg_duration_sec") is not None)
            else None
        )
        survival_prob = (
            float(comp["smoothed_survival_prob"])
            if has_encounters
            else 0.9091
        )
        confidence = float(comp["confidence"]) if has_encounters else 0.0

        if has_encounters and comp.get("measured_xp_per_min") is not None:
            xp_source = "measured"
            measured_xp_per_min = float(comp["measured_xp_per_min"])
        elif kh_rows:
            total_xp = sum(max(0, int(r["xp_gained"] or 0)) for r in kh_rows)
            durations = [
                float(r["time_to_kill_sec"])
                for r in kh_rows
                if r["time_to_kill_sec"] is not None and float(r["time_to_kill_sec"]) > 0
            ]
            if durations:
                xp_source = "measured"
                total_min = max(0.05, sum(durations) / 60.0)
                measured_xp_per_min = round(total_xp / total_min, 2)
                if avg_duration_sec is None:
                    avg_duration_sec = round(sum(durations) / len(durations), 3)
                if not has_encounters:
                    confidence = round(len(kh_rows) / (len(kh_rows) + 4.0), 4)
            else:
                xp_source = "estimated_baseline"
                avg_xp = total_xp / len(kh_rows)
                estimated_xp_per_min = round(avg_xp * 6.0, 2)
                if not has_encounters:
                    confidence = round(len(kh_rows) / (len(kh_rows) + 6.0), 4)
        else:
            est_xp_val: Optional[float] = None
            if has_encounters and comp.get("avg_xp") is not None:
                est_xp_val = float(comp["avg_xp"])
            else:
                base = self.db.conn.execute(
                    "SELECT avg_xp FROM mob_xp_baselines WHERE LOWER(mob_name) IN (LOWER(?), LOWER(?))",
                    (clean, bare),
                ).fetchone()
                if base and float(base["avg_xp"] or 0) > 0:
                    est_xp_val = float(base["avg_xp"])
            if est_xp_val is not None and est_xp_val > 0:
                xp_source = "estimated_baseline"
                estimated_xp_per_min = round(est_xp_val * 6.0, 2)

        # Bounded exploration bonus for safe untested/low-sample mobs; ZERO for excluded/unsafe mobs
        if safety_excluded:
            exploration_bonus = 0.0
        elif xp_source == "untested" and not (
            has_encounters and int(comp.get("deaths") or 0) > 0
        ):
            exploration_bonus = 90.0
        elif (
            xp_source == "measured"
            and measured_xp_per_min is not None
            and measured_xp_per_min <= 0.0
            and confidence >= 0.35
        ):
            exploration_bonus = 0.0
        elif confidence < 0.75 and survival_prob >= 0.70:
            exploration_bonus = round((1.0 - confidence) * 60.0, 2)
        else:
            exploration_bonus = 0.0
        exploration_bonus = round(max(0.0, min(MAX_EXPLORATION_BONUS, exploration_bonus)), 2)

        repeat_kill_count = self.get_repeat_kill_count(clean or mob_name)
        killtrack_xp_multiplier = self.compute_killtrack_xp_multiplier(repeat_kill_count)
        rotation_filler = bool(
            not safety_excluded
            and self._is_cartobot_rotation_filler(clean or mob_name, st)
        )
        if safety_excluded:
            effective_xp_per_min = 0.0
            score = 0.0
        else:
            base_rate = (
                measured_xp_per_min
                if measured_xp_per_min is not None
                else (estimated_xp_per_min or 0.0)
            )
            conf_mult = (0.75 + 0.25 * confidence) if xp_source == "measured" else 1.0
            effective_xp_per_min = round(
                base_rate * survival_prob * conf_mult * killtrack_xp_multiplier, 2
            )
            score = effective_xp_per_min + exploration_bonus
            if rotation_filler:
                # Fillers are a last-resort FIFO refresh: any positive-XP prey
                # remains more valuable, but a proven safe filler beats idling.
                score += 0.5
            if (
                self.lessons is not None
                and player_state is not None
                and hasattr(self.lessons, "action_bonus")
            ):
                ctx = self.lessons.build_context_key(
                    task_type="hunting",
                    player_state=player_state,
                    room_or_step=str(room_key or player_state.get("room_key") or ""),
                )
                score += self.lessons.action_bonus(ctx, f"hunt:{clean.lower()}") * 25.0

        knowledge_guidance_meta: dict[str, Any] = {}
        if self.knowledge is not None:
            try:
                g_enc = self.knowledge.get_effective_guidance(
                    clean or mob_name,
                    domain="combat_encounter",
                    class_name=st.get("class_name"),
                    level=st_lvl,
                )
                g_mech = self.knowledge.get_effective_guidance(
                    clean or mob_name,
                    domain="combat_mechanic",
                    class_name=st.get("class_name"),
                    level=st_lvl,
                )
                res_acts = list(g_mech.get("resistant_actions") or [])
                imm_acts = list(g_mech.get("immune_actions") or [])
                if not safety_excluded and (res_acts or imm_acts):
                    score = max(0.0, score - 10.0 * len(res_acts) - 15.0 * len(imm_acts))
                knowledge_guidance_meta = {
                    "prefer_empirical": bool(g_enc.get("prefer_empirical_override")),
                    "contradictions": bool(g_enc.get("contradictions_detected") or g_mech.get("contradictions_detected")),
                    "immune_actions": imm_acts,
                    "resistant_actions": res_acts,
                }
            except Exception:
                knowledge_guidance_meta = {}

        if self.world_intel is not None and hasattr(self.world_intel, "get_discovery_guidance"):
            try:
                dg = self.world_intel.get_discovery_guidance(
                    entity_type="mob", entity_name=clean or mob_name
                )
                ver_facts = [
                    f for f in (dg.get("verified_facts") or [])
                    if f.get("provenance") != "player_supplied"
                ]
                untested = list(dg.get("untested_claims") or [])
                if not safety_excluded:
                    for vf in ver_facts:
                        fn = str(vf.get("field_name") or "").lower()
                        if fn == "immunity":
                            score = max(0.0, score - 12.0)
                        elif fn == "xp_bonus":
                            score += 10.0
                knowledge_guidance_meta["discovery_verified_count"] = len(ver_facts)
                knowledge_guidance_meta["discovery_untested_count"] = len(untested)
                knowledge_guidance_meta["discovery_open_contradictions"] = len(dg.get("open_contradictions") or [])
            except Exception:
                pass

        return {
            "mob_name": clean or mob_name,
            "score": round(max(0.0, score), 2),
            "xp_source": xp_source,
            "measured_xp_per_min": measured_xp_per_min,
            "estimated_xp_per_min": estimated_xp_per_min,
            "effective_xp_per_min": effective_xp_per_min,
            "repeat_kill_count": repeat_kill_count,
            "killtrack_xp_multiplier": killtrack_xp_multiplier,
            "rotation_filler": rotation_filler,
            "avg_duration_sec": avg_duration_sec,
            "survival_prob": round(survival_prob, 4),
            "confidence": round(confidence, 4),
            "exploration_bonus": exploration_bonus,
            "safety_excluded": safety_excluded,
            "exclusion_reason": exclusion_reason,
            "knowledge_guidance": knowledge_guidance_meta,
        }

    def score_mob_xp_per_min(
        self, mob_name: str, player_state: Optional[dict[str, Any]] = None
    ) -> float:
        return float(self.evaluate_mob_value(mob_name, player_state)["score"])

    def _mobs_in_current_room(
        self,
        player_state: dict[str, Any],
        room_lines: Optional[list[str]] = None,
    ) -> list[str]:
        candidates: list[str] = []
        seen_low: set[str] = set()

        def _add(raw_entry: str) -> None:
            name = clean_mob_name_from_presence(raw_entry)
            low = name.lower()
            if name and low not in seen_low:
                seen_low.add(low)
                candidates.append(name)

        if room_lines:
            parsed = parse_look_block(
                room_lines, fallback_area=str(player_state.get("room_area") or "Unknown Area")
            )
            for m in parsed.mobs_seen:
                _add(m)
            # Also check raw lines that match presence suffix in case lines weren't full look block
            for l in room_lines:
                plain = strip_ansi(l).strip()
                if PRESENCE_SUFFIX_RE.search(plain):
                    _add(plain)

        rk = player_state.get("room_key")
        if rk:
            room = self.db.get_room(rk)
            if room and room.get("mobs_seen_json"):
                try:
                    raw_list = json.loads(room["mobs_seen_json"])
                    if isinstance(raw_list, list):
                        for item in raw_list:
                            _add(str(item))
                except json.JSONDecodeError:
                    pass
        return candidates

    _GENERIC_CONSIDER_SUBJECT_WORDS = frozenset(
        ARTICLE_STOPWORDS
        | {
            "you", "your", "it", "they", "them", "he", "she", "him", "her",
            "perfect", "even", "easy", "trivial", "tough", "fair", "match",
            "matched", "evenly", "fight", "kill", "stomp", "needle", "ant",
            "cake", "piece", "park", "walk", "problem", "challenge", "luck",
            "little", "bit", "lot", "much", "far", "way", "out", "league",
            "death", "mad", "madman", "madness", "suicide", "scratching",
            "no", "very", "slightly", "weaker", "stronger", "tougher",
            "lesser", "under", "skill", "level", "easily", "defeat",
        }
    )

    @classmethod
    def _consider_reply_matches_mob(cls, consider_text: str, mob_name: str) -> bool:
        """Verify any named subject in consider_text shares at least one word with the room line/mob."""
        if not consider_text or not mob_name:
            return False
        cleaned_mob = clean_mob_name_from_presence(mob_name) or strip_ansi(mob_name).strip()
        room_words = {
            re.sub(r"[^a-z0-9]", "", tok.lower())
            for tok in (cleaned_mob + " " + strip_ansi(mob_name)).split()
        } - ARTICLE_STOPWORDS - {""}
        if not room_words:
            return True

        plain_reply = strip_ansi(consider_text).strip()
        m_subj = re.match(
            r"^(?P<subj>.+?)\s+(?:is|are|looks?|seems?|would|could|will)\b",
            plain_reply,
            re.IGNORECASE,
        )
        subj_phrase = m_subj.group("subj") if m_subj else ""
        subj_words = {
            re.sub(r"[^a-z0-9]", "", tok.lower())
            for tok in subj_phrase.split()
        } - cls._GENERIC_CONSIDER_SUBJECT_WORDS - {""}

        if not subj_words:
            # Also check named target in "no match for <X>" / "defeat <X>" if subject was "You"
            m_obj = re.search(
                r"\b(?:no\s+match\s+for|defeat|kill|slaughter)\s+(?P<obj>[^.!?]+)",
                plain_reply,
                re.IGNORECASE,
            )
            if m_obj:
                subj_words = {
                    re.sub(r"[^a-z0-9]", "", tok.lower())
                    for tok in m_obj.group("obj").split()
                } - cls._GENERIC_CONSIDER_SUBJECT_WORDS - {""}

        if not subj_words:
            # Generic consider text with no named mob subject (e.g. "The perfect match!")
            return True
        return bool(subj_words & room_words)

    def _consider_marks_far_stronger(self, consider_text: str, player_level: int) -> bool:
        if not consider_text:
            return True
        if FAR_STRONGER_CONSIDER_RE.search(consider_text):
            return True
        from dod_bot_pkg.bosses import BossEngine

        if FAR_STRONGER_CONSIDER_RE.search(consider_text or ""):
            return True
        eval_fn = (
            self.bosses.evaluate_consider
            if (self.bosses is not None and hasattr(self.bosses, "evaluate_consider"))
            else BossEngine.evaluate_consider
        )
        tier_name, _, far_stronger, parsed_lvl = eval_fn(consider_text)
        if far_stronger:
            return True
        if parsed_lvl is not None and int(parsed_lvl) >= int(player_level) + 4:
            return True
        if tier_name == "unknown" and parsed_lvl is None:
            return True
        return False

    def _has_dangerous_room_bystander(
        self,
        mobs_here: list[str],
        player_state: dict[str, Any],
        *,
        room_key: Optional[str],
    ) -> Optional[str]:
        """Return reason string if an aggressive lethal bystander or dangerous crowd guards this room."""
        if not mobs_here:
            return None
        lvl = int(player_state.get("level") or 1)
        # Cartobot's proven strong_bystander guard refuses five-or-more-mob
        # rooms regardless of HP; unknown telemetry must never weaken this guard.
        if len(mobs_here) >= 5:
            return f"overcrowded_room:{len(mobs_here)}_mobs"

        for mob_name in mobs_here:
            clean = clean_mob_name_from_presence(mob_name)
            if not clean:
                continue
            bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip()
            mob_row = self.db.conn.execute(
                "SELECT aggro, mob_level, consider_text FROM mobs WHERE LOWER(name) IN (LOWER(?), LOWER(?)) LIMIT 1",
                (clean, bare),
            ).fetchone()
            # Cartobot exempts only mobs it has already beaten reliably; a
            # non-aggressive mob can still join a fight as an assistant/guard.
            if "traveling merchant" in clean.lower():
                continue
            profile = self.db.get_mob_combat_profile(
                bare or clean,
                player_level=lvl,
                gear_score=self.db.get_gear_metrics().get("gear_score"),
                now_utc=self._wall_clock(),
            )
            comp = profile.get("comparable") or {}
            wins = int(comp.get("victories") or 0)
            flees = int(comp.get("flees") or 0)
            deaths = int(comp.get("deaths") or 0)
            if wins >= 5 and deaths == 0 and flees * 5 <= wins:
                continue

            if mob_row and mob_row["mob_level"] is not None and int(mob_row["mob_level"]) >= lvl + 3:
                return f"strong_high_level_bystander:{clean}"
            if mob_row and mob_row["consider_text"] and self._consider_marks_far_stronger(
                str(mob_row["consider_text"]), lvl
            ):
                return f"strong_consider_bystander:{clean}"
            if self.bosses is not None:
                danger = self.bosses.compute_mob_danger(
                    bare or clean, area=player_state.get("room_area"), room_key=room_key
                )
                if danger.far_stronger or danger.is_boss_or_hard:
                    return f"dangerous_bystander:{clean}"
        return None

    async def pick_target(
        self,
        player_state: dict[str, Any],
        *,
        room_lines: Optional[list[str]] = None,
        confirm_consider: bool = True,
    ) -> dict[str, Any]:
        """Select safest highest-XP/min mob in room, confirm via `consider`, and set `active_hunt_target`."""
        rk = player_state.get("room_key")
        lvl = int(player_state.get("level") or 1)
        last_recheck_lvl = self.db.get_kv("last_outleveled_recheck_level")
        if last_recheck_lvl is None or lvl > int(last_recheck_lvl):
            self.recheck_outleveled_targets(lvl)
        if rk and hasattr(self.db, "is_room_no_combat") and self.db.is_room_no_combat(rk):
            self.db.set_kv("active_hunt_target", None)
            self.db.set_kv("active_hunt_keyword", None)
            dest = self.find_mob_room_destination(player_state)
            return {
                "found": False,
                "reason": "no_combat_room",
                "excluded": [],
                "destination": dest,
            }
        mobs_here = self._mobs_in_current_room(player_state, room_lines=room_lines)
        bystander_reason = self._has_dangerous_room_bystander(
            mobs_here, player_state, room_key=rk
        )
        if bystander_reason:
            self.db.set_kv("active_hunt_target", None)
            self.db.set_kv("active_hunt_keyword", None)
            dest = self.find_mob_room_destination(player_state)
            return {
                "found": False,
                "reason": bystander_reason,
                "excluded": [{"mob_name": m, "reason": bystander_reason} for m in mobs_here],
                "destination": dest,
            }

        ranked: list[tuple[float, dict[str, Any], str]] = []
        excluded: list[dict[str, str]] = []
        for mob_name in mobs_here:
            excl, why = self.is_excluded_mob(mob_name, player_state, room_key=rk)
            if excl:
                excluded.append({"mob_name": mob_name, "reason": why})
                continue
            eval_info = self.evaluate_mob_value(mob_name, player_state, room_key=rk)
            ranked.append((float(eval_info["score"]), eval_info, mob_name))

        ranked.sort(key=lambda item: (-item[0], item[2].lower()))

        for score, eval_info, mob_name in ranked:
            kws = derive_mob_keywords(mob_name)
            # Filter out keywords that failed repeatedly in lessons if alternatives exist
            if self.lessons is not None and hasattr(self.lessons, "should_avoid"):
                ctx = self.lessons.build_context_key(
                    task_type="hunting",
                    player_state=player_state,
                    room_or_step=str(rk or ""),
                )
                filtered_kws = [k for k in kws if not self.lessons.should_avoid(ctx, f"consider:{k}")[0]]
                if filtered_kws:
                    kws = filtered_kws

            chosen_kw: Optional[str] = None
            consider_text = ""
            far_stronger_detected = False

            if confirm_consider:
                for kw in kws:
                    cd_key = f"hunting:consider:{rk or 'room'}:{kw}"
                    try:
                        res = await self.gate.send(
                            f"consider {kw}",
                            cooldown_key=cd_key,
                            respect_cooldown=False,
                        )
                    except FailedActionError:
                        continue

                    joined = "\n".join(strip_ansi(l).strip() for l in (res.lines or []) if strip_ansi(l).strip())
                    low_j = joined.lower()
                    missing_target = any(
                        p in low_j
                        for p in (
                            "aren't here",
                            "not here",
                            "do not see",
                            "don't see",
                            "nobody here",
                            "kill whom",
                            "consider whom",
                        )
                    )
                    if res.outcome != "ok" or missing_target:
                        if missing_target and rk and hasattr(self.db, "remove_mob_from_room"):
                            self.db.remove_mob_from_room(rk, mob_name=mob_name, keyword=kw)
                        if self.lessons is not None and hasattr(self.lessons, "record_outcome"):
                            ctx = self.lessons.build_context_key(
                                task_type="hunting",
                                player_state=player_state,
                                room_or_step=str(rk or ""),
                            )
                            self.lessons.record_outcome(ctx, f"consider:{kw}", "missing_target", success=False)
                        continue

                    if not self._consider_reply_matches_mob(joined, mob_name):
                        if self.lessons is not None and hasattr(self.lessons, "record_outcome"):
                            ctx = self.lessons.build_context_key(
                                task_type="hunting",
                                player_state=player_state,
                                room_or_step=str(rk or ""),
                            )
                            self.lessons.record_outcome(ctx, f"consider:{kw}", "wrong_target_subject", success=False)
                        continue

                    consider_text = joined
                    parsed_lvl = None
                    if self.bosses is not None and hasattr(self.bosses, "evaluate_consider"):
                        _, _, _, parsed_lvl = self.bosses.evaluate_consider(consider_text)
                    self.db.upsert_mob(
                        name=mob_name,
                        consider_text=consider_text or None,
                        mob_level=parsed_lvl,
                    )
                    self.record_consider_timestamp(mob_name)
                    if self._consider_marks_far_stronger(consider_text, lvl):
                        far_stronger_detected = True
                        excluded.append({"mob_name": mob_name, "reason": "consider_far_stronger"})
                        break
                    chosen_kw = kw
                    break
            else:
                chosen_kw = kws[0]

            if far_stronger_detected or chosen_kw is None:
                continue

            self.db.set_kv("active_hunt_target", mob_name)
            self.db.set_kv("active_hunt_keyword", chosen_kw)
            return {
                "found": True,
                "mob_name": mob_name,
                "keyword": chosen_kw,
                "xp_per_min": score,
                "xp_source": eval_info["xp_source"],
                "measured_xp_per_min": eval_info["measured_xp_per_min"],
                "survival_prob": eval_info["survival_prob"],
                "confidence": eval_info["confidence"],
                "exploration_bonus": eval_info["exploration_bonus"],
                "avg_duration_sec": eval_info["avg_duration_sec"],
                "consider_text": consider_text,
                "excluded": excluded,
            }

        # Clear stale target if current room had none usable
        self.db.set_kv("active_hunt_target", None)
        self.db.set_kv("active_hunt_keyword", None)
        dest = self.find_mob_room_destination(player_state)
        return {
            "found": False,
            "reason": "no_safe_mobs_in_room",
            "excluded": excluded,
            "destination": dest,
        }

    @staticmethod
    def _mob_matches_target(candidate_mob: str, target_mob: str) -> bool:
        c_clean = clean_mob_name_from_presence(candidate_mob) or str(candidate_mob or "").strip()
        t_clean = clean_mob_name_from_presence(target_mob) or str(target_mob or "").strip()
        if not c_clean or not t_clean:
            return False
        if c_clean.lower() == t_clean.lower():
            return True
        c_norm, _, _ = normalize_mob_identity(c_clean)
        t_norm, _, _ = normalize_mob_identity(t_clean)
        if c_norm and t_norm and c_norm == t_norm:
            return True
        c_words = set(re.findall(r"[a-z0-9']+", c_norm or c_clean.lower())) - ARTICLE_STOPWORDS
        t_words = set(re.findall(r"[a-z0-9']+", t_norm or t_clean.lower())) - ARTICLE_STOPWORDS
        if t_words and t_words.issubset(c_words):
            return True
        return False

    @staticmethod
    def compute_killtrack_size(level: int) -> int:
        """SMAUG pcdata->killed FIFO ring size: URANGE(2, (level + 3) * 25 / 100, 25)."""
        return max(2, min(25, (max(1, int(level)) + 3) * 25 // 100))

    @staticmethod
    def compute_round_xp_taper(mob_level: int, player_level: int) -> float:
        """SMAUG fight.c xp_compute worth taper: max(0, min(13, mob_level - player_level + 10)) / 13.0."""
        return float(max(0, min(13, int(mob_level) - int(player_level) + 10))) / 13.0

    @staticmethod
    def compute_killtrack_xp_multiplier(kills_already_recorded: int) -> float:
        """Mirror SMAUG fight.c's repeat-kind XP taper used by Cartobot.

        The count is the number of prior kills of this mob kind still present
        in the character's FIFO kill ring, before the next fight is started.
        """
        count = max(0, int(kills_already_recorded or 0))
        if count >= 20:
            return 0.0
        multiplier = (20.0 - count) / 20.0
        if count > 15:
            multiplier /= 3.0
        elif count > 10:
            multiplier /= 2.0
        return round(multiplier, 6)

    @staticmethod
    def _normalize_killtrack_ring(raw_ring: Any) -> list[dict[str, Any]]:
        if not isinstance(raw_ring, list):
            return []
        merged: list[dict[str, Any]] = []
        by_mob: dict[str, dict[str, Any]] = {}
        for item in raw_ring:
            if not isinstance(item, dict):
                continue
            mob = str(item.get("mob") or "").strip().lower()
            if not mob:
                continue
            cnt = max(1, int(item.get("count") or 1))
            if mob in by_mob:
                by_mob[mob]["count"] = min(50, int(by_mob[mob]["count"]) + cnt)
                if item.get("xp") is not None:
                    by_mob[mob]["xp"] = item.get("xp")
                by_mob[mob]["best_xp"] = max(
                    int(by_mob[mob].get("best_xp") or 0),
                    int(item.get("best_xp") or item.get("xp") or 0),
                )
                if item.get("best_paid_ts") is not None:
                    by_mob[mob]["best_paid_ts"] = item.get("best_paid_ts")
                if item.get("ts") is not None:
                    by_mob[mob]["ts"] = item.get("ts")
            else:
                entry = {
                    "mob": mob,
                    "count": min(50, cnt),
                    "xp": item.get("xp"),
                    "best_xp": max(0, int(item.get("best_xp") or item.get("xp") or 0)),
                    "best_paid_ts": item.get("best_paid_ts"),
                    "ts": item.get("ts"),
                }
                by_mob[mob] = entry
                merged.append(entry)
        return merged

    def record_mob_zero_xp(self, mob_name: str, level: int) -> None:
        clean = clean_mob_name_from_presence(mob_name) or str(mob_name or "").strip()
        bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip().lower()
        if not bare:
            return
        marks = self.db.get_kv("mob_zero_xp_levels")
        if not isinstance(marks, dict):
            marks = {}
        prior = marks.get(bare)
        marks[bare] = min(int(prior), int(level)) if prior is not None else int(level)
        self.db.set_kv("mob_zero_xp_levels", marks)

    def clear_mob_zero_xp(self, mob_name: str) -> None:
        clean = clean_mob_name_from_presence(mob_name) or str(mob_name or "").strip()
        bare = re.sub(r"^(?:a|an|the)\\s+", "", clean, flags=re.IGNORECASE).strip().lower()
        if not bare:
            return
        marks = self.db.get_kv("mob_zero_xp_levels")
        if isinstance(marks, dict) and bare in marks:
            marks.pop(bare, None)
            self.db.set_kv("mob_zero_xp_levels", marks)

    def is_mob_zero_xp(self, mob_name: str, level: int) -> bool:
        clean = clean_mob_name_from_presence(mob_name) or str(mob_name or "").strip()
        bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip().lower()
        if not bare:
            return False
        marks = self.db.get_kv("mob_zero_xp_levels")
        if not isinstance(marks, dict):
            return False
        marked_level = marks.get(bare)
        try:
            return marked_level is not None and int(level) >= int(marked_level)
        except (TypeError, ValueError):
            return False

    def record_kill_in_ring(
        self,
        mob_name: str,
        *,
        level: Optional[int] = None,
        xp_gained: Optional[int] = None,
    ) -> dict[str, Any]:
        """Track distinct mob kinds in a SMAUG-sized FIFO ring (distinguishing repeat exhaustion from noxp)."""
        clean = clean_mob_name_from_presence(mob_name) or str(mob_name or "").strip()
        if not clean:
            return {"count": 0, "cap": 2, "exhausted": False}
        bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip().lower()
        eff_lvl = int(level if level is not None else (self.db.get_character_state().get("level") or 1))
        cap = self.compute_killtrack_size(eff_lvl)
        ring = self._normalize_killtrack_ring(self.db.get_kv("killtrack_fifo_ring"))
        now_u = self._now_utc()
        matched: Optional[dict[str, Any]] = None
        prior_count = 0
        for entry in ring:
            if entry["mob"] == bare:
                prior_count = int(entry.get("count") or 1)
                entry["count"] = min(50, prior_count + 1)
                entry["xp"] = xp_gained
                entry["best_xp"] = max(
                    int(entry.get("best_xp") or 0),
                    int(xp_gained or 0),
                )
                if xp_gained is not None and int(xp_gained) >= 3000:
                    entry["best_paid_ts"] = now_u
                entry["ts"] = now_u
                matched = entry
                break
        if matched is None:
            prior_count = 0
            matched = {
                "mob": bare,
                "count": 1,
                "xp": xp_gained,
                "best_xp": max(0, int(xp_gained or 0)),
                "best_paid_ts": now_u if xp_gained is not None and int(xp_gained) >= 3000 else None,
                "ts": now_u,
            }
            ring.append(matched)
        if len(ring) > cap:
            ring = ring[-cap:]
        self.db.set_kv("killtrack_fifo_ring", ring)
        # Only a zero-XP first kill is evidence of a genuinely non-paying mob.
        # Later zeroes may be the SMAUG repeat-kind killtrack penalty (>=16).
        if xp_gained is not None and int(xp_gained) > 0:
            self.clear_mob_zero_xp(bare)
        elif (
            xp_gained is not None
            and int(xp_gained) <= 0
            and prior_count < 16
            and int(matched.get("best_xp") or 0) <= 0
        ):
            self.record_mob_zero_xp(bare, eff_lvl)
        cnt = int(matched["count"])
        return {"mob": bare, "count": cnt, "cap": cap, "exhausted": cnt >= 16}

    def _cartobot_rotation_needed(self, *, now_utc: Optional[float] = None) -> bool:
        """Mirror Cartobot's worn-earner trigger using the live SMAUG kill FIFO.

        Only recently paid earners (>=3,000 XP within 24h) count. Rotation starts
        when their XP-weighted remaining payout falls below 60% of fresh value.
        """
        now = float(now_utc if now_utc is not None else self._now_utc())
        ring = self._normalize_killtrack_ring(self.db.get_kv("killtrack_fifo_ring"))
        earners: list[tuple[int, int]] = []
        for entry in ring:
            best_xp = max(
                0,
                int(entry.get("best_xp") or entry.get("xp") or 0),
            )
            ts = float(entry.get("best_paid_ts") or entry.get("ts") or 0.0)
            count = max(0, int(entry.get("count") or 0))
            if best_xp < 3000 or count < 9 or ts <= 0 or now - ts > 86400:
                continue
            earners.append((best_xp, count))
        fresh_value = sum(xp for xp, _ in earners)
        if fresh_value <= 0:
            return False
        remaining_value = sum(
            xp * self.compute_killtrack_xp_multiplier(count)
            for xp, count in earners
        )
        return remaining_value < 0.60 * fresh_value

    def _is_cartobot_rotation_filler(
        self,
        mob_name: str,
        player_state: dict[str, Any],
    ) -> bool:
        """Allow only proven-safe, off-ring zero-XP prey to rotate worn earners."""
        lvl = int(player_state.get("level") or 1)
        if not self._cartobot_rotation_needed():
            return False
        if not self.is_mob_zero_xp(mob_name, lvl):
            return False

        bare = re.sub(r"^(?:a|an|the)\s+", "", mob_name, flags=re.IGNORECASE).strip().lower()
        ring = self._normalize_killtrack_ring(self.db.get_kv("killtrack_fifo_ring"))
        if any(str(entry.get("mob") or "").lower() == bare for entry in ring):
            return False

        row = self.db.conn.execute(
            "SELECT mob_level, consider_text FROM mobs WHERE LOWER(name) IN (LOWER(?), LOWER(?)) LIMIT 1",
            (mob_name, bare),
        ).fetchone()
        if not row or row["mob_level"] is None or int(row["mob_level"]) > lvl:
            return False
        if self.bosses is None or not hasattr(self.bosses, "evaluate_consider"):
            return False
        tier, _, far_stronger, _ = self.bosses.evaluate_consider(row["consider_text"])
        if far_stronger or tier not in ("easy", "trivial", "even"):
            return False

        profile = self.db.get_mob_combat_profile(
            mob_name,
            player_level=lvl,
            gear_score=self.db.get_gear_metrics().get("gear_score"),
            now_utc=self._wall_clock(),
        )
        comp = profile.get("comparable") or {}
        wins = int(comp.get("victories") or 0)
        losses = int(comp.get("flees") or 0) + int(comp.get("deaths") or 0)
        return wins >= 5 and losses * 20 <= wins

    def get_repeat_kill_count(self, mob_name: str) -> int:
        clean = clean_mob_name_from_presence(mob_name) or str(mob_name or "").strip()
        bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip().lower()
        if not bare:
            return 0
        ring = self._normalize_killtrack_ring(self.db.get_kv("killtrack_fifo_ring"))
        return sum(int(item.get("count") or 1) for item in ring if item.get("mob") == bare)

    def is_mob_killtrack_exhausted(self, mob_name: str, *, threshold: int = 16) -> bool:
        """True when a mob hits >= threshold inside the SMAUG pcdata->killed ring without permanent noxp."""
        return self.get_repeat_kill_count(mob_name) >= int(threshold)

    def record_consider_timestamp(self, mob_name: str, now_utc: Optional[float] = None) -> None:
        clean = clean_mob_name_from_presence(mob_name) or str(mob_name or "").strip()
        bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip().lower()
        if not bare:
            return
        ts_map = self.db.get_kv("mob_consider_ts")
        if not isinstance(ts_map, dict):
            ts_map = {}
        ts_map[bare] = float(now_utc if now_utc is not None else self._now_utc())
        self.db.set_kv("mob_consider_ts", ts_map)

    def is_consider_stale(self, mob_name: str, *, max_age_sec: float = 3600.0) -> bool:
        clean = clean_mob_name_from_presence(mob_name) or str(mob_name or "").strip()
        bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip().lower()
        if not bare:
            return True
        ts_map = self.db.get_kv("mob_consider_ts")
        if not isinstance(ts_map, dict) or bare not in ts_map:
            return True
        try:
            return (self._now_utc() - float(ts_map[bare])) >= float(max_age_sec)
        except (TypeError, ValueError):
            return True

    def mark_room_unreachable(
        self, room_key: str, *, reason: str = "move_failed", cooldown_sec: float = 180.0
    ) -> None:
        if not room_key:
            return
        if hasattr(self.gate, "_cooldowns"):
            gate_clk = getattr(self.gate, "_clock", None)
            now_g = float(gate_clk()) if callable(gate_clk) else self._now_utc()
            self.gate._cooldowns[f"hunting:unreach:{room_key}"] = (
                1,
                now_g + float(cooldown_sec),
            )

    def is_room_temporarily_unreachable(self, room_key: Optional[str]) -> bool:
        if not room_key:
            return False
        if hasattr(self.gate, "is_on_cooldown"):
            return bool(self.gate.is_on_cooldown(f"hunting:unreach:{room_key}"))
        return False

    def _forbidden_room_keys(
        self, player_state: dict[str, Any]
    ) -> tuple[set[str], dict[str, dict[str, Any]]]:
        lvl = int(player_state.get("level") or 1)
        now_utc = self._now_utc()
        forbidden_keys: set[str] = set()
        all_rooms = self.db.conn.execute("SELECT * FROM rooms").fetchall()
        room_map: dict[str, dict[str, Any]] = {str(r["room_key"]): dict(r) for r in all_rooms}
        repo_telem: dict[int, dict[str, Any]] = {}
        try:
            from dod_bot_pkg.knowledge_access import get_repository_room_telemetry

            vnums = {
                int(rd["vnum"])
                for rd in room_map.values()
                if rd.get("vnum") is not None
            }
            if vnums:
                repo_telem = get_repository_room_telemetry(self.db, vnums=vnums)
        except Exception:
            repo_telem = {}
        for r_key, r_data in room_map.items():
            rv = r_data.get("vnum")
            if rv is not None and int(rv) in repo_telem:
                rt = repo_telem[int(rv)]
                r_data["archive_death_room"] = bool(rt.get("archive_death_room"))
                r_data["archive_unexplored_exit_room"] = bool(rt.get("archive_unexplored_exit_room"))
                r_data["archive_visit_count"] = rt.get("archive_visit_count")
                r_data["archive_telemetry_provenance"] = rt.get("provenance")
            if (
                r_data.get("dangerous")
                or r_data.get("aggro_on_entry")
                or (hasattr(self.db, "is_room_no_combat") and self.db.is_room_no_combat(r_key))
                or (hasattr(self.db, "is_room_quarantined") and self.db.is_room_quarantined(r_key, now_utc=now_utc))
            ):
                forbidden_keys.add(r_key)
                continue
            if self.db.is_yigos_room(r_key) and lvl < self.ankheg_min_level:
                east_ex = self.db.get_room_exit(r_key, "east")
                if east_ex and east_ex.get("to_room_key"):
                    forbidden_keys.add(str(east_ex["to_room_key"]))
            if lvl < self.ankheg_min_level and self.is_keep_eastern_wing_room(r_data):
                forbidden_keys.add(r_key)
        return forbidden_keys, room_map

    def recheck_outleveled_targets(
        self, new_level: Optional[int] = None
    ) -> dict[str, Any]:
        """Re-evaluate previously avoided mobs after leveling up (preserving permanent/zero-XP avoids)."""
        st = self.db.get_character_state()
        eff_lvl = int(new_level if new_level is not None else (st.get("level") or 1))
        self.db.set_kv("last_outleveled_recheck_level", eff_lvl)

        flee_map = self.db.get_kv("flee_avoid_mobs")
        unlocked: list[str] = []
        if isinstance(flee_map, dict) and flee_map:
            kept: dict[str, Any] = {}
            for m_key, f_entry in flee_map.items():
                if isinstance(f_entry, dict):
                    raw_lvl = f_entry.get("char_level")
                    if raw_lvl is None:
                        raw_lvl = f_entry.get("level")
                    f_lvl_int = int(raw_lvl or 0)
                else:
                    f_lvl_int = int(f_entry or 0)
                if eff_lvl > f_lvl_int:
                    unlocked.append(str(m_key))
                else:
                    kept[str(m_key)] = f_entry
            if unlocked:
                self.db.set_kv("flee_avoid_mobs", kept)

        recheck_eligible: list[str] = []
        rows = self.db.conn.execute(
            "SELECT name, mob_level, kill_level FROM mobs WHERE COALESCE(kill_level, mob_level) IS NOT NULL"
        ).fetchall()
        for r in rows:
            mname = str(r["name"])
            if hasattr(self.db, "is_mob_permanently_avoided") and self.db.is_mob_permanently_avoided(mname):
                continue
            if self.is_mob_zero_xp(mname, eff_lvl):
                continue
            eff_kl = (
                self.bosses.compute_effective_mob_kill_level(mname, player_state={**st, "level": eff_lvl})
                if (self.bosses is not None and hasattr(self.bosses, "compute_effective_mob_kill_level"))
                else (r["kill_level"] if r["kill_level"] is not None else r["mob_level"])
            )
            if eff_kl is not None and (int(eff_kl) <= eff_lvl + 1 or self.is_consider_stale(mname)):
                recheck_eligible.append(mname)

        return {
            "level": eff_lvl,
            "unlocked_flee_avoids": unlocked,
            "recheck_eligible": recheck_eligible,
        }

    async def pursue_fleeing_target(
        self,
        mob_name: str,
        direction: str,
        player_state: Optional[dict[str, Any]] = None,
        *,
        mapper: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Safely pursue a fleeing target ONLY when HP >= 70%, exit is verified, and destination is safe."""
        st = player_state if player_state is not None else self.db.get_character_state()
        clean_mob = clean_mob_name_from_presence(mob_name) or strip_ansi(str(mob_name or "")).strip()
        dir_low = str(direction or "").strip().lower()
        if not clean_mob or not dir_low:
            return {"pursued": False, "reason": "invalid_target_or_direction"}

        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        if hp_cur is None or hp_max is None or int(hp_max) <= 0:
            return {"pursued": False, "reason": "hp_telemetry_unknown"}
        if int(hp_cur) < 0 or (float(hp_cur) / float(hp_max)) < 0.70:
            return {"pursued": False, "reason": "hp_below_70pct"}

        cur_rk = st.get("room_key")
        excl, excl_why = self.is_excluded_mob(clean_mob, st, room_key=cur_rk)
        if excl:
            return {"pursued": False, "reason": f"target_excluded:{excl_why}"}

        if not cur_rk:
            return {"pursued": False, "reason": "unknown_current_room"}

        ex = self.db.get_room_exit(str(cur_rk), dir_low)
        if not ex or not ex.get("verified") or ex.get("is_locked") or ex.get("blocked_reason"):
            return {"pursued": False, "reason": f"exit_not_verified_or_blocked:{dir_low}"}
        now_utc = self._now_utc()
        if ex.get("failure_cooldown_until_utc") and float(ex["failure_cooldown_until_utc"]) > now_utc:
            return {"pursued": False, "reason": f"exit_on_cooldown:{dir_low}"}

        dest_rk = ex.get("to_room_key")
        lvl = int(st.get("level") or 1)
        if dest_rk:
            dest_room = self.db.get_room(str(dest_rk))
            if not dest_room:
                return {"pursued": False, "reason": "unmapped_destination"}
            if dest_room.get("dangerous") or dest_room.get("aggro_on_entry"):
                return {"pursued": False, "reason": "destination_dangerous_or_aggro"}
            if hasattr(self.db, "is_room_no_combat") and self.db.is_room_no_combat(str(dest_rk)):
                return {"pursued": False, "reason": "destination_no_combat"}
            if hasattr(self.db, "is_room_quarantined") and self.db.is_room_quarantined(str(dest_rk), now_utc=now_utc):
                return {"pursued": False, "reason": "destination_quarantined"}
            if lvl < self.ankheg_min_level and self.is_keep_eastern_wing_room(dest_room):
                return {"pursued": False, "reason": "destination_eastern_keep_hazard"}
            dest_area = str(dest_room.get("area") or "").strip()
            if dest_area and self.area_readiness is not None:
                rep = self.area_readiness.evaluate_area_for_mapping(dest_area)
                if not rep.safe:
                    why_list = getattr(rep, "reasons", None) or []
                    why_txt = ",".join(str(r) for r in why_list) if why_list else "area_unsafe"
                    return {"pursued": False, "reason": f"destination_area_unsafe:{why_txt}"}
        else:
            return {"pursued": False, "reason": "destination_room_unknown"}

        if mapper is not None:
            ok, mv_res = await mapper.step_move(dir_low)
            return {
                "pursued": bool(ok),
                "mob_name": clean_mob,
                "direction": dir_low,
                "to_room_key": dest_rk,
                "reason": "moved" if ok else f"move_failed:{getattr(mv_res, 'outcome', 'error')}",
            }

        try:
            res = await self.gate.send(dir_low, cooldown_key=f"hunting:pursue:{cur_rk}:{dir_low}")
        except FailedActionError as exc:
            return {"pursued": False, "reason": str(exc)}
        return {
            "pursued": res.outcome == "ok",
            "mob_name": clean_mob,
            "direction": dir_low,
            "to_room_key": dest_rk,
            "reason": res.outcome,
        }

    def _evaluate_spawn_respawn_readiness(
        self,
        spawn_row: dict[str, Any],
        *,
        now_utc: Optional[float] = None,
    ) -> tuple[bool, float, str]:
        now_ts = float(now_utc if now_utc is not None else self._now_utc())
        state = str(spawn_row.get("state") or "observed_in_room")
        if state in ("confirmed_present", "respawn_confirmed", "observed_in_room"):
            return True, 0.0, state
        if state == "absent_or_killed":
            kill_ts = spawn_row.get("last_confirmed_kill_ts")
            absent_ts = spawn_row.get("last_absent_at_ts")
            obs_interval = spawn_row.get("observed_respawn_interval_sec")
            if kill_ts is not None:
                elapsed = max(0.0, now_ts - float(kill_ts))
                if obs_interval is not None and float(obs_interval) > 0.0:
                    ready_at = float(obs_interval) * 0.90
                    if elapsed >= ready_at:
                        return True, 0.0, "respawn_due"
                    return False, round(ready_at - elapsed, 1), "respawn_cooling"
                # Killed once without observed interval yet: brief circuit cooldown before re-checking
                if elapsed >= 25.0:
                    return True, 0.0, "respawn_unmeasured_recheck"
                return False, round(25.0 - elapsed, 1), "kill_cooldown"
            if absent_ts is not None:
                elapsed_abs = max(0.0, now_ts - float(absent_ts))
                if elapsed_abs >= 45.0:
                    return True, 0.0, "absent_recheck_due"
                return False, round(45.0 - elapsed_abs, 1), "recent_absent_cooldown"
            return False, 30.0, "absent_unknown_ts"
        return True, 0.0, state

    def find_target_spawn_locations(
        self,
        target_mob: str,
        player_state: dict[str, Any],
        *,
        include_current_room: bool = False,
    ) -> list[dict[str, Any]]:
        """Resolve all reachable safe spawn rooms for target_mob, ranked by presence, respawn, XP & steps."""
        cur_key = player_state.get("room_key")
        if not cur_key or not target_mob:
            return []
        cur_area = str(player_state.get("room_area") or "").strip()
        lvl = int(player_state.get("level") or 1)
        now_utc = self._now_utc()
        forbidden_keys, room_map = self._forbidden_room_keys(player_state)

        candidates_by_room: dict[str, dict[str, Any]] = {}

        if hasattr(self.db, "get_mob_spawns"):
            spawn_rows = self.db.get_mob_spawns(target_mob)
        else:
            spawn_rows = self.db.conn.execute(
                "SELECT * FROM mob_spawns ORDER BY seen_count DESC"
            ).fetchall()

        for sr in spawn_rows:
            sdict = dict(sr)
            rk_s = str(sdict.get("room_key") or "")
            if not rk_s or rk_s not in room_map or rk_s in forbidden_keys:
                continue
            if not include_current_room and rk_s == cur_key:
                continue
            if self.is_room_temporarily_unreachable(rk_s):
                continue
            cname = clean_mob_presence_name(str(sdict.get("mob_name") or "")) or str(sdict.get("mob_name") or "").strip()
            if not self._mob_matches_target(cname, target_mob):
                continue
            ready, wait_rem, ready_reason = self._evaluate_spawn_respawn_readiness(
                sdict, now_utc=now_utc
            )
            prev = candidates_by_room.get(rk_s)
            if prev is None or (ready and not prev["respawn_ready"]) or float(sdict.get("confidence") or 0) > prev["confidence"]:
                candidates_by_room[rk_s] = {
                    "room_key": rk_s,
                    "mob_name": cname,
                    "state": str(sdict.get("state") or "observed_in_room"),
                    "confidence": float(sdict.get("confidence") or 0.5),
                    "respawn_confidence": float(sdict.get("respawn_confidence") or 0.0),
                    "observed_respawn_interval_sec": sdict.get("observed_respawn_interval_sec"),
                    "respawn_sample_count": int(sdict.get("respawn_sample_count") or 0),
                    "respawn_ready": ready,
                    "cooldown_remaining": wait_rem,
                    "readiness_reason": ready_reason,
                    "seen_count": int(sdict.get("seen_count") or 1),
                    "live_room_seen": False,
                }

        for r_key, r_data in room_map.items():
            if (not include_current_room and r_key == cur_key) or r_key in forbidden_keys:
                continue
            if self.is_room_temporarily_unreachable(r_key):
                continue
            if not r_data.get("mobs_seen_json"):
                continue
            try:
                raw = json.loads(r_data["mobs_seen_json"])
            except Exception:
                continue
            if not isinstance(raw, list):
                continue
            for m in raw:
                cname = clean_mob_presence_name(str(m))
                if not cname or not self._mob_matches_target(cname, target_mob):
                    continue
                if r_key in candidates_by_room:
                    candidates_by_room[r_key]["live_room_seen"] = True
                    candidates_by_room[r_key]["respawn_ready"] = True
                    candidates_by_room[r_key]["cooldown_remaining"] = 0.0
                    candidates_by_room[r_key]["state"] = "confirmed_present"
                else:
                    candidates_by_room[r_key] = {
                        "room_key": r_key,
                        "mob_name": cname,
                        "state": "confirmed_present",
                        "confidence": 0.75,
                        "respawn_confidence": 0.0,
                        "observed_respawn_interval_sec": None,
                        "respawn_sample_count": 0,
                        "respawn_ready": True,
                        "cooldown_remaining": 0.0,
                        "readiness_reason": "live_room_seen",
                        "seen_count": 1,
                        "live_room_seen": True,
                    }

        leave_keep_lvl = (
            self.ladder.get_leave_keep_level()
            if (self.ladder is not None and hasattr(self.ladder, "get_leave_keep_level"))
            else 12
        )
        results: list[dict[str, Any]] = []
        for rk_cand, info in candidates_by_room.items():
            r_data = room_map[rk_cand]
            area_cand = str(r_data.get("area") or "")
            if self.area_readiness is not None and area_cand:
                try:
                    if not self.area_readiness.evaluate_area_for_mapping(area_cand).safe:
                        continue
                except Exception:
                    pass
            band_bonus = self._score_area_level_fit(area_cand, lvl)
            if band_bonus <= -400.0:
                continue
            excl, _ = self.is_excluded_mob(info["mob_name"], player_state, room_key=rk_cand)
            if excl:
                continue

            if rk_cand == cur_key:
                path: list[tuple[str, str]] = []
            else:
                path = find_shortest_path(
                    self.db,
                    cur_key,
                    rk_cand,
                    avoid_dangerous=True,
                    char_level=lvl,
                    ankheg_min_level=self.ankheg_min_level,
                    now_utc=now_utc,
                    repository_death_room_penalty=100,
                )
                if not path or any(step_key in forbidden_keys for _, step_key in path):
                    continue

            mob_score = self.score_mob_xp_per_min(info["mob_name"], player_state)
            presence_bonus = 220.0 if info["state"] in ("confirmed_present", "respawn_confirmed") else (80.0 if info["respawn_ready"] else -260.0)
            conf_bonus = (info["confidence"] * 45.0) + (info["respawn_confidence"] * 35.0)
            same_area_bonus = 60.0 if (cur_area and area_cand.lower() == cur_area.lower()) else 0.0
            keep_west_bonus = 120.0 if (lvl <= leave_keep_lvl and self.is_keep_western_wing_room(r_data)) else 0.0
            archive_death_penalty = -260.0 if r_data.get("archive_death_room") else 0.0
            archive_visits = max(0, int(r_data.get("archive_visit_count") or 0))
            archive_visit_bonus = min(24.0, archive_visits * 0.15)
            total_score = (
                mob_score
                + presence_bonus
                + conf_bonus
                + same_area_bonus
                + keep_west_bonus
                + band_bonus
                + archive_death_penalty
                + archive_visit_bonus
                - (len(path) * 15.0)
            )
            kws = derive_mob_keywords(info["mob_name"])
            results.append(
                {
                    **info,
                    "area": area_cand,
                    "title": r_data.get("title"),
                    "keyword": kws[0] if kws else info["mob_name"].split()[-1],
                    "xp_per_min": mob_score,
                    "path": path,
                    "steps": len(path),
                    "score": round(total_score, 2),
                    "western_wing": self.is_keep_western_wing_room(r_data),
                    "archive_death_room": bool(r_data.get("archive_death_room")),
                    "archive_visit_count": r_data.get("archive_visit_count"),
                }
            )

        results.sort(
            key=lambda x: (
                0 if x["respawn_ready"] else 1,
                -float(x["score"]),
                int(x["steps"]),
                str(x["room_key"]),
            )
        )
        return results

    def find_target_area_discovery_destination(
        self,
        target_mob: Optional[str],
        player_state: dict[str, Any],
        *,
        preferred_area: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Find nearest reachable safe unexplored frontier or unsearched room in target/safe areas."""
        cur_key = player_state.get("room_key")
        if not cur_key:
            return None
        cur_area = str(player_state.get("room_area") or "").strip()
        lvl = int(player_state.get("level") or 1)
        now_utc = self._now_utc()
        forbidden_keys, room_map = self._forbidden_room_keys(player_state)

        preferred_areas: list[str] = []
        seen_a: set[str] = set()

        def _add_area(a: Optional[str]) -> None:
            s = str(a or "").strip()
            if s and s.lower() not in seen_a and s != "Unknown Area":
                seen_a.add(s.lower())
                preferred_areas.append(s)

        _add_area(preferred_area)
        if target_mob and hasattr(self.db, "get_mob_areas"):
            for ma in self.db.get_mob_areas(target_mob):
                _add_area(ma.get("area"))
        _add_area(cur_area)

        def _area_allowed(area_name: str) -> bool:
            if not area_name:
                return True
            if "ankheg" in area_name.lower() and lvl < self.ankheg_min_level:
                return False
            if self.area_readiness is not None:
                try:
                    if not self.area_readiness.evaluate_area_for_mapping(area_name).safe:
                        return False
                except Exception:
                    pass
            return self._score_area_level_fit(area_name, lvl) > -400.0

        # 1. Reachable frontier rooms with safe unexplored exits
        frontier_rows = self.db.conn.execute(
            """
            SELECT DISTINCT r.room_key, r.area, r.title
            FROM rooms r
            JOIN room_exits re ON re.from_room_key = r.room_key
            WHERE re.to_room_key IS NULL
              AND re.blocked_reason IS NULL
              AND COALESCE(re.is_permanent, 0) = 0
              AND (re.failure_cooldown_until_utc IS NULL OR re.failure_cooldown_until_utc <= ?)
              AND r.dangerous = 0
              AND r.aggro_on_entry = 0
            """,
            (now_utc,),
        ).fetchall()

        best_frontier: Optional[dict[str, Any]] = None
        best_frontier_rank = (-999999.0, 999999)
        for fr in frontier_rows:
            rk_f = str(fr["room_key"])
            area_f = str(fr["area"] or "")
            if self.is_room_temporarily_unreachable(rk_f):
                continue
            if not _area_allowed(area_f):
                continue
            if rk_f in forbidden_keys and rk_f != cur_key:
                continue
            if lvl < self.ankheg_min_level and rk_f in room_map and self.is_keep_eastern_wing_room(room_map[rk_f]):
                continue
            if rk_f == cur_key:
                path: list[tuple[str, str]] = []
            else:
                path = find_shortest_path(
                    self.db,
                    cur_key,
                    rk_f,
                    avoid_dangerous=True,
                    char_level=lvl,
                    ankheg_min_level=self.ankheg_min_level,
                    now_utc=now_utc,
                    repository_death_room_penalty=100,
                )
                if not path or any(step_key in forbidden_keys for _, step_key in path):
                    continue
            area_match_bonus = 200.0 if area_f.lower() in seen_a else 0.0
            pref_bonus = 120.0 if (preferred_area and area_f.lower() == preferred_area.strip().lower()) else 0.0
            fit = self._score_area_level_fit(area_f, lvl)
            rank_score = pref_bonus + area_match_bonus + fit - len(path) * 15.0
            cand = {
                "action": "discover_mob",
                "discovery_mode": "frontier",
                "room_key": rk_f,
                "area": area_f,
                "title": fr["title"],
                "target_mob": target_mob,
                "path": path,
                "steps": len(path),
                "score": round(rank_score, 2),
            }
            if (rank_score, -len(path)) > best_frontier_rank:
                best_frontier_rank = (rank_score, -len(path))
                best_frontier = cand
        if best_frontier is not None:
            return best_frontier

        # 2. If no unexplored exit is mapped yet, navigate to a different safe room in preferred/current area
        for area_cand in preferred_areas:
            if not _area_allowed(area_cand):
                continue
            rooms_in_a = self.db.conn.execute(
                """
                SELECT room_key, area, title, last_seen
                FROM rooms
                WHERE LOWER(area) = LOWER(?) AND dangerous = 0 AND aggro_on_entry = 0
                ORDER BY last_seen ASC, vnum ASC
                """,
                (area_cand,),
            ).fetchall()
            for rr in rooms_in_a:
                rk_r = str(rr["room_key"])
                if rk_r == cur_key or rk_r in forbidden_keys or self.is_room_temporarily_unreachable(rk_r):
                    continue
                if hasattr(self.gate, "is_on_cooldown") and target_mob:
                    norm_t, _, _ = normalize_mob_identity(target_mob)
                    if self.gate.is_on_cooldown(f"hunting:discover_checked:{norm_t}:{rk_r}"):
                        continue
                path = find_shortest_path(
                    self.db,
                    cur_key,
                    rk_r,
                    avoid_dangerous=True,
                    char_level=lvl,
                    ankheg_min_level=self.ankheg_min_level,
                    now_utc=now_utc,
                    repository_death_room_penalty=100,
                )
                if not path or any(step_key in forbidden_keys for _, step_key in path):
                    continue
                return {
                    "action": "discover_mob",
                    "discovery_mode": "area_sweep",
                    "room_key": rk_r,
                    "area": str(rr["area"] or area_cand),
                    "title": rr["title"],
                    "target_mob": target_mob,
                    "path": path,
                    "steps": len(path),
                }
        return None

    def plan_target_acquisition(
        self,
        target_mob: str,
        player_state: dict[str, Any],
        *,
        preferred_area: Optional[str] = None,
    ) -> dict[str, Any]:
        """Determine whether target_mob can be fought here, routed to, discovered, or is unavailable."""
        cur_key = player_state.get("room_key")
        if not cur_key:
            kws = derive_mob_keywords(target_mob)
            return {
                "action": "in_room",
                "reason": "no_room_context",
                "mob_name": target_mob,
                "keyword": kws[0] if kws else target_mob,
            }

        cur_room = self.db.get_room(str(cur_key))
        no_combat_here = (
            (hasattr(self.db, "is_room_no_combat") and self.db.is_room_no_combat(cur_key))
            or bool(cur_room and (cur_room.get("dangerous") or cur_room.get("aggro_on_entry")))
            or (
                cur_room is not None
                and int(player_state.get("level") or 1) < self.ankheg_min_level
                and self.is_keep_eastern_wing_room(cur_room)
            )
        )

        if not no_combat_here:
            mobs_here = self._mobs_in_current_room(player_state)
            bystander_why = self._has_dangerous_room_bystander(
                mobs_here, player_state, room_key=cur_key
            )
            if not bystander_why:
                for m_here in mobs_here:
                    if not self._mob_matches_target(m_here, target_mob):
                        continue
                    excl, why_ex = self.is_excluded_mob(m_here, player_state, room_key=cur_key)
                    if not excl:
                        kws = derive_mob_keywords(m_here)
                        return {
                            "action": "in_room",
                            "mob_name": m_here,
                            "keyword": kws[0] if kws else m_here.split()[-1],
                            "room_key": cur_key,
                            "reason": "target_present_in_room",
                        }

        # Not in current safe combat room -> resolve known spawn rooms first
        spawns = self.find_target_spawn_locations(
            target_mob, player_state, include_current_room=False
        )
        ready_spawns = [s for s in spawns if s.get("respawn_ready")]
        if ready_spawns:
            best = ready_spawns[0]
            return {
                "action": "move_to_mob_room",
                **best,
                "candidates": ready_spawns,
                "reason": f"spawn_{best.get('readiness_reason') or best.get('state')}",
            }

        # No ready spawn room -> try discovery in target/safe frontier
        disc = self.find_target_area_discovery_destination(
            target_mob,
            player_state,
            preferred_area=preferred_area,
        )
        if disc is not None:
            return disc

        # Only cooling spawns left: short bounded wait ONLY if safe here and due soon
        if spawns and not no_combat_here:
            soonest = min(spawns, key=lambda x: float(x.get("cooldown_remaining") or 999.0))
            wait_sec = float(soonest.get("cooldown_remaining") or 999.0)
            if wait_sec <= 15.0:
                return {
                    "action": "wait_respawn",
                    "target_mob": target_mob,
                    "wait_sec": wait_sec,
                    "room_key": soonest["room_key"],
                    "reason": f"respawn_due_in_{wait_sec:.1f}s",
                }

        return {
            "action": "unavailable",
            "target_mob": target_mob,
            "reason": "no_reachable_spawn_or_frontier",
        }

    async def query_where_targets(self, target_mob: Optional[str] = None) -> list[dict[str, str]]:
        """Run `where` ONLY if verified in command_registry and new area/target information is expected."""
        if not hasattr(self.db, "is_command_verified") or not self.db.is_command_verified("where"):
            return []
        if self.gate.is_on_cooldown("hunting:where"):
            return []
        st_pre = self.db.get_character_state()
        area_pre = str(st_pre.get("room_area") or "").strip().lower()
        rk_pre = str(st_pre.get("room_key") or "")
        live_intel = getattr(self.gate, "live_intel", None)
        mob_epoch = int(getattr(live_intel, "mob_event_epoch", 0) or 0)
        now_ts = self._now_utc()
        if self._last_where_snapshot is not None:
            old_area, old_rk, old_epoch, old_ts, old_rows = self._last_where_snapshot
            age = now_ts - old_ts
            if old_area == area_pre and old_epoch == mob_epoch:
                ttl = self._where_same_room_ttl_sec if old_rk == rk_pre else self._where_same_area_ttl_sec
                if age < ttl:
                    return list(old_rows)
        try:
            res = await self.gate.send("where", cooldown_key="hunting:where")
        except FailedActionError:
            return []
        if res.outcome != "ok" or not res.lines:
            self._last_where_snapshot = (area_pre, rk_pre, mob_epoch, self._now_utc(), [])
            return []

        plain_lines = [strip_ansi(l).rstrip() for l in res.lines if strip_ansi(l).strip()]
        area_name = parse_where_area(plain_lines, self.db)
        st = self.db.get_character_state()
        self_name = str(st.get("char_name") or "").strip().lower()
        found: list[dict[str, str]] = []

        for line in plain_lines:
            low = line.lower().strip()
            if (
                low.startswith("players near you")
                or low.startswith("you are ")
                or low.startswith("area:")
                or low == "none"
            ):
                continue
            m_row = re.match(r"^([A-Za-z][A-Za-z' -]{1,36}?)\s{2,}(.+?)\s*$", line.strip())
            if not m_row:
                continue
            ent = clean_mob_presence_name(m_row.group(1))
            room_title = m_row.group(2).strip()
            if not ent or not room_title:
                continue
            if self_name and ent.lower() == self_name:
                continue
            if self._is_known_player_name(ent):
                continue
            if area_name and hasattr(self.db, "record_mob_area_inhabitant"):
                self.db.record_mob_area_inhabitant(ent, area_name, source="where", confidence=0.45)
            found.append({"mob_name": ent, "room_title": room_title, "area": area_name or ""})
        eff_area = str(area_name or area_pre).strip().lower()
        self._last_where_snapshot = (eff_area, rk_pre, mob_epoch, self._now_utc(), list(found))
        return found

    @staticmethod
    def is_keep_eastern_wing_room(room: dict[str, Any]) -> bool:
        area_low = str(room.get("area") or "").lower()
        if "hobgoblin keep" not in area_low:
            return False
        hay = f"{room.get('title') or ''} {room.get('description') or ''} {room.get('danger_reason') or ''} {room.get('aggro_mob_name') or ''}".lower()
        if "ankheg" in hay or "east wing" in hay or "eastern wing" in hay:
            return True
        if int(room.get("dangerous") or 0) or int(room.get("aggro_on_entry") or 0):
            return True
        return False

    @staticmethod
    def is_keep_western_wing_room(room: dict[str, Any]) -> bool:
        area_low = str(room.get("area") or "").lower()
        if "hobgoblin keep" not in area_low:
            return False
        hay = f"{room.get('title') or ''} {room.get('description') or ''} {room.get('mobs_seen_json') or ''}".lower()
        vnum = int(room.get("vnum") or 0)
        return (
            "west wing" in hay
            or "western wing" in hay
            or "outer courtyard" in hay
            or "orc thief" in hay
            or (1607 <= vnum <= 1609)
        )

    def find_mob_room_destination(
        self,
        player_state: dict[str, Any],
        target_mob: Optional[str] = None,
        *,
        prefer_easy: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Find nearest reachable safe room containing huntable mobs (honoring respawn & circuit efficiency)."""
        cur_key = player_state.get("room_key")
        if not cur_key:
            return None
        if target_mob:
            spawns = self.find_target_spawn_locations(
                target_mob, player_state, include_current_room=False
            )
            ready = [s for s in spawns if s.get("respawn_ready")]
            return ready[0] if ready else (spawns[0] if spawns else None)

        cur_area = str(player_state.get("room_area") or "").strip()
        lvl = int(player_state.get("level") or 1)
        now_utc = self._now_utc()
        forbidden_keys, room_map = self._forbidden_room_keys(player_state)

        # Collect candidate rooms with mobs from rooms.mobs_seen_json or ready mob_spawns
        candidate_mobs: dict[str, list[tuple[str, float]]] = {}
        for r_key, r_data in room_map.items():
            if r_key == cur_key or r_key in forbidden_keys or self.is_room_temporarily_unreachable(r_key):
                continue
            if r_data.get("mobs_seen_json"):
                try:
                    raw = json.loads(r_data["mobs_seen_json"])
                    if isinstance(raw, list):
                        for m in raw:
                            cname = clean_mob_presence_name(str(m))
                            if cname:
                                candidate_mobs.setdefault(r_key, []).append((cname, 220.0))
                except json.JSONDecodeError:
                    pass

        spawn_rows = self.db.conn.execute(
            "SELECT * FROM mob_spawns ORDER BY confidence DESC, seen_count DESC"
        ).fetchall()
        for sr in spawn_rows:
            sdict = dict(sr)
            rk_s = str(sdict.get("room_key") or "")
            if rk_s == cur_key or rk_s in forbidden_keys or rk_s not in room_map or self.is_room_temporarily_unreachable(rk_s):
                continue
            cname = clean_mob_presence_name(str(sdict.get("mob_name") or ""))
            if not cname:
                continue
            ready, _, _ = self._evaluate_spawn_respawn_readiness(sdict, now_utc=now_utc)
            if not ready and sdict.get("state") == "absent_or_killed":
                # Keep as low-priority fallback ONLY if never marked absent recently
                bonus = -260.0
            else:
                bonus = 220.0 if sdict.get("state") in ("confirmed_present", "respawn_confirmed") else 80.0
            bonus += float(sdict.get("confidence") or 0.5) * 40.0
            if not any(existing_m == cname for existing_m, _ in candidate_mobs.get(rk_s, [])):
                candidate_mobs.setdefault(rk_s, []).append((cname, bonus))

        best_choice: Optional[dict[str, Any]] = None
        best_score = -1e9

        for rk_cand, mob_list in candidate_mobs.items():
            r_data = room_map[rk_cand]
            safe_mobs: list[tuple[float, str]] = []
            for mname, pres_bonus in mob_list:
                excl, _ = self.is_excluded_mob(mname, player_state, room_key=rk_cand)
                if not excl:
                    if prefer_easy:
                        ev = self.evaluate_mob_value(mname, player_state, room_key=rk_cand)
                        surv = float(ev.get("survival_prob") or 0.9)
                        dur = float(ev.get("avg_duration_sec") or 8.0)
                        bare = re.sub(r"^(?:a|an|the)\s+", "", mname, flags=re.IGNORECASE).strip()
                        mrow = self.db.conn.execute(
                            "SELECT mob_level, kill_level FROM mobs WHERE LOWER(name) IN (LOWER(?), LOWER(?)) LIMIT 1",
                            (mname, bare),
                        ).fetchone()
                        mlvl = None
                        if mrow:
                            mlvl = mrow["mob_level"] if mrow["mob_level"] is not None else mrow["kill_level"]
                        level_margin = (lvl - int(mlvl)) if mlvl is not None else 0
                        # Reward easy lower/equal-level fast high-survival prey; penalize boss/hard targets
                        easy_score = (surv * 200.0) + max(-60.0, min(80.0, level_margin * 18.0)) - min(60.0, dur * 1.5)
                        if self.bosses is not None:
                            danger = self.bosses.compute_mob_danger(
                                bare or mname, area=r_data.get("area"), room_key=rk_cand
                            )
                            if danger.is_boss_or_hard:
                                easy_score -= 300.0
                        safe_mobs.append((easy_score + pres_bonus, mname))
                    else:
                        safe_mobs.append((self.score_mob_xp_per_min(mname, player_state) + pres_bonus, mname))
            if not safe_mobs:
                continue

            path = find_shortest_path(
                self.db,
                cur_key,
                rk_cand,
                avoid_dangerous=True,
                char_level=lvl,
                ankheg_min_level=self.ankheg_min_level,
                now_utc=now_utc,
                repository_death_room_penalty=100,
            )
            if not path:
                continue
            if any(step_key in forbidden_keys for _, step_key in path):
                continue

            safe_mobs.sort(key=lambda x: (-x[0], x[1]))
            top_combined, top_mob = safe_mobs[0]
            top_xp = self.score_mob_xp_per_min(top_mob, player_state)
            area_cand = str(r_data.get("area") or "")
            if self.area_readiness is not None and area_cand:
                rep = self.area_readiness.evaluate_area_for_mapping(area_cand)
                if not rep.safe:
                    continue
            band_bonus = self._score_area_level_fit(area_cand, lvl)
            if band_bonus <= -400.0:
                continue
            if prefer_easy:
                band_bonus = max(-50.0, band_bonus * 0.25)
            leave_keep_lvl = (
                self.ladder.get_leave_keep_level()
                if (self.ladder is not None and hasattr(self.ladder, "get_leave_keep_level"))
                else 12
            )
            same_area_bonus = 80.0 if (cur_area and area_cand.lower() == cur_area.lower()) else 0.0
            keep_west_bonus = (
                250.0
                if (lvl <= leave_keep_lvl and self.is_keep_western_wing_room(r_data))
                else 0.0
            )
            archive_death_penalty = -260.0 if r_data.get("archive_death_room") else 0.0
            archive_visits = max(0, int(r_data.get("archive_visit_count") or 0))
            archive_visit_bonus = min(24.0, archive_visits * 0.15)
            step_penalty = len(path) * (20.0 if prefer_easy else 15.0)
            score = (
                top_combined
                + same_area_bonus
                + keep_west_bonus
                + band_bonus
                + archive_death_penalty
                + archive_visit_bonus
                - step_penalty
            )
            if score > best_score:
                best_score = score
                best_choice = {
                    "room_key": rk_cand,
                    "area": area_cand,
                    "title": r_data.get("title"),
                    "mob_name": top_mob,
                    "keyword": derive_mob_keywords(top_mob)[0],
                    "xp_per_min": top_xp,
                    "path": path,
                    "steps": len(path),
                    "western_wing": self.is_keep_western_wing_room(r_data),
                    "archive_death_room": bool(r_data.get("archive_death_room")),
                    "archive_visit_count": r_data.get("archive_visit_count"),
                }

        return best_choice

    def _score_area_level_fit(self, area_name: str, char_level: int) -> float:
        """Score how well an area's level band matches char_level across Lv 1 -> 100."""
        if not area_name:
            return 0.0
        row = self.db.conn.execute(
            "SELECT rec_min_level, rec_max_level, avg_mob_level FROM areas WHERE LOWER(name) = LOWER(?) LIMIT 1",
            (area_name.strip(),),
        ).fetchone()
        lad = self.db.conn.execute(
            "SELECT min_level, max_level FROM area_ladder WHERE LOWER(area) = LOWER(?) LIMIT 1",
            (area_name.strip(),),
        ).fetchone()
        mn = (
            row["rec_min_level"]
            if (row and row["rec_min_level"] is not None)
            else (lad["min_level"] if lad and lad["min_level"] is not None else None)
        )
        mx = (
            row["rec_max_level"]
            if (row and row["rec_max_level"] is not None)
            else (lad["max_level"] if lad and lad["max_level"] is not None else None)
        )
        if mn is not None and int(mn) > char_level + 2:
            return -500.0
        if mn is not None and mx is not None:
            if int(mn) <= char_level <= int(mx):
                # Prefer areas whose upper bound isn't way below char_level
                center = (int(mn) + int(mx)) / 2.0
                return 220.0 - abs(char_level - center) * 4.0
            if char_level > int(mx):
                over = char_level - int(mx)
                return max(-250.0, 40.0 - over * 35.0)
        return 0.0

    def find_best_hunting_zone_or_room(
        self,
        player_state: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Choose the highest-scoring safe mob room or graduation zone for Lv 1 -> 100."""
        cur_key = player_state.get("room_key")
        cur_area = str(player_state.get("room_area") or "").strip()
        lvl = int(player_state.get("level") or 1)

        if self.area_readiness is not None:
            res_chk = self.area_readiness.evaluate_resources_to_continue_leveling(
                area_name=cur_area or None,
                target_mob=self.db.get_kv("active_hunt_target"),
            )
            if not res_chk.get("continue", True):
                return {
                    "action": "recover",
                    "recommended_action": res_chk.get("recommended_action", "rest"),
                    "readiness": res_chk,
                }

        dest = self.find_mob_room_destination(player_state)
        if dest is not None:
            return {"action": "move_to_mob_room", **dest}

        # No known mob room reached yet -> pick best safe level-banded area to relocate/explore
        xp_ranks: dict[str, float] = {}
        if self.learning is not None and hasattr(self.learning, "rank_zones_by_xp_per_minute"):
            for z in self.learning.rank_zones_by_xp_per_minute(player_level=lvl):
                xp_ranks[str(z["area"]).strip().lower()] = float(z.get("xp_per_minute") or 0.0)

        candidate_areas: list[str] = []
        seen_low: set[str] = set()
        for r in self.db.conn.execute(
            "SELECT DISTINCT area FROM rooms WHERE dangerous = 0 AND area IS NOT NULL"
        ).fetchall():
            a = str(r["area"]).strip()
            if a and a.lower() not in seen_low:
                seen_low.add(a.lower())
                candidate_areas.append(a)
        for r in self.db.conn.execute("SELECT name FROM areas").fetchall():
            a = str(r["name"]).strip()
            if a and a.lower() not in seen_low:
                seen_low.add(a.lower())
                candidate_areas.append(a)
        for ca in self.db.list_cartobot_areas():
            a = str(ca.get("area") or "").strip()
            if a and a.lower() not in seen_low:
                seen_low.add(a.lower())
                candidate_areas.append(a)

        gear_bonus_by_area: dict[str, float] = {}
        try:
            for ci in self.db.list_cartobot_items():
                an = str(ci.get("area_name") or "").strip().lower()
                if an:
                    gear_bonus_by_area[an] = min(80.0, gear_bonus_by_area.get(an, 0.0) + 20.0)
        except Exception:
            pass

        best_zone: Optional[dict[str, Any]] = None
        best_score = -1e9
        if cur_area:
            cur_safe = True
            if "ankheg" in cur_area.lower() and lvl < self.ankheg_min_level:
                cur_safe = False
            elif self.area_readiness is not None:
                try:
                    cur_safe = bool(self.area_readiness.evaluate_area_for_mapping(cur_area).safe)
                except Exception:
                    cur_safe = True
            if cur_safe:
                cur_fit = self._score_area_level_fit(cur_area, lvl)
                if cur_fit > -400.0:
                    best_score = cur_fit + xp_ranks.get(cur_area.lower(), 0.0)
        for area in candidate_areas:
            if area.lower() == cur_area.lower():
                continue
            if "ankheg" in area.lower() and lvl < self.ankheg_min_level:
                continue
            if self.area_readiness is not None:
                rep = self.area_readiness.evaluate_area_for_mapping(area)
                if not rep.safe:
                    continue
            fit = self._score_area_level_fit(area, lvl)
            if fit <= -400.0:
                continue
            xp_rate = xp_ranks.get(area.lower(), 0.0)
            target_rooms = self.db.conn.execute(
                "SELECT room_key, title FROM rooms WHERE LOWER(area) = LOWER(?) AND dangerous = 0 ORDER BY vnum ASC",
                (area,),
            ).fetchall()
            chosen_path = None
            chosen_rk = None
            uses_cartobot = False
            if cur_key and target_rooms:
                for tr in target_rooms:
                    p = find_shortest_path(
                        self.db,
                        cur_key,
                        tr["room_key"],
                        avoid_dangerous=True,
                        char_level=lvl,
                        ankheg_min_level=self.ankheg_min_level,
                        now_utc=self._now_utc(),
                        repository_death_room_penalty=100,
                    )
                    if p:
                        chosen_path = p
                        chosen_rk = tr["room_key"]
                        break
            if cur_key and not chosen_path:
                # Optional fallback over unified/Cartobot corridor priors if local path unavailable
                cb_targets = self.db.list_cartobot_rooms(area=area)
                for tr in target_rooms:
                    p_uni = find_shortest_path(
                        self.db,
                        cur_key,
                        tr["room_key"],
                        avoid_dangerous=True,
                        char_level=lvl,
                        ankheg_min_level=self.ankheg_min_level,
                        now_utc=self._now_utc(),
                        allow_cartobot=True,
                        repository_death_room_penalty=100,
                    )
                    if p_uni:
                        chosen_path = p_uni
                        chosen_rk = tr["room_key"]
                        uses_cartobot = True
                        break
                if not chosen_path and cb_targets:
                    for cr in cb_targets[:5]:
                        rk_cb = f"{int(cr['vnum'])}::{cr['name']}::{cr['area']}"
                        p_uni = find_shortest_path(
                            self.db,
                            cur_key,
                            rk_cb,
                            avoid_dangerous=True,
                            char_level=lvl,
                            ankheg_min_level=self.ankheg_min_level,
                            now_utc=self._now_utc(),
                            allow_cartobot=True,
                            repository_death_room_penalty=100,
                        )
                        if p_uni:
                            chosen_path = p_uni
                            chosen_rk = rk_cb
                            uses_cartobot = True
                            break
            if cur_key and not chosen_path:
                continue
            if not target_rooms and not chosen_rk:
                continue
            provenance_penalty = 25.0 if uses_cartobot else 0.0
            score = (
                fit
                + xp_rate
                + gear_bonus_by_area.get(area.lower(), 0.0)
                - (len(chosen_path) * 10.0 if chosen_path else 50.0)
                - provenance_penalty
            )
            if score > best_score:
                best_score = score
                best_zone = {
                    "action": "relocate_zone",
                    "area": area,
                    "room_key": chosen_rk,
                    "path": chosen_path or [],
                    "uses_cartobot": uses_cartobot,
                    "score": round(score, 2),
                }
        return best_zone
