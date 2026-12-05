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
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import CLERK_MOB_RE, find_shortest_path, parse_look_block
from dod_bot_pkg.parser import MOB_GREETING_RE, strip_ansi

logger = logging.getLogger("dod_hunting")

MAX_EXPLORATION_BONUS = 120.0

EXCLUDED_NPC_ROLE_RE = re.compile(
    r"\b(?:shopkeepers?|merchant|grocer|armourer|armorer|weaponsmith|blacksmith|"
    r"vendor|barkeep|innkeeper|bartender|tanner|jeweler|apothecary|healers?|"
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
        self.ankheg_min_level = int(ankheg_min_level)
        if wall_clock is not None:
            self._wall_clock = wall_clock
        elif bosses is not None and callable(getattr(bosses, "_now_utc", None)):
            self._wall_clock = bosses._now_utc
        elif bosses is not None and callable(getattr(bosses, "_wall_clock", None)):
            self._wall_clock = bosses._wall_clock
        else:
            self._wall_clock = time.time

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
        if self._is_shopkeeper_name(clean):
            return True, "shopkeeper_or_service_npc"
        if self._is_quest_giver_name(clean):
            return True, "quest_giver"
        if self._is_guard_name(clean):
            return True, "guard_hunting_disabled"
        if self._is_known_player_name(clean):
            return True, "player_character"
        if self.ladder is not None and self.ladder.is_roaming_aggro_mob(clean):
            return True, "roaming_aggro"
        if self.db.match_roaming_aggro(clean) is not None:
            return True, "roaming_aggro"
        if hasattr(self.db, "is_mob_permanently_avoided") and self.db.is_mob_permanently_avoided(clean):
            return True, "permanent_avoid"
        if hasattr(self.db, "is_mob_flee_avoided") and self.db.is_mob_flee_avoided(clean, lvl):
            return True, "fled_previously_wait_level_up"
        if hasattr(self.db, "is_mob_zero_xp") and self.db.is_mob_zero_xp(clean, lvl):
            return True, "zero_xp_mob"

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
            if self.combat is not None and mob_row["mob_alignment"]:
                if not self.combat.is_mob_alignment_safe(mob_row["mob_alignment"]):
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
            effective_xp_per_min = round(base_rate * survival_prob * conf_mult, 2)
            score = effective_xp_per_min + exploration_bonus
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

        return {
            "mob_name": clean or mob_name,
            "score": round(max(0.0, score), 2),
            "xp_source": xp_source,
            "measured_xp_per_min": measured_xp_per_min,
            "estimated_xp_per_min": estimated_xp_per_min,
            "effective_xp_per_min": effective_xp_per_min,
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
        hp_cur = player_state.get("hp_cur")
        hp_max = player_state.get("hp_max")
        lvl = int(player_state.get("level") or 1)
        hp_frac = (
            float(hp_cur) / float(hp_max)
            if (hp_cur is not None and hp_max and int(hp_max) > 0)
            else 1.0
        )
        if len(mobs_here) >= 5 and hp_frac < 0.80:
            return f"overcrowded_room_while_wounded:{len(mobs_here)}_mobs"

        for mob_name in mobs_here:
            clean = clean_mob_name_from_presence(mob_name)
            if not clean:
                continue
            bare = re.sub(r"^(?:a|an|the)\s+", "", clean, flags=re.IGNORECASE).strip()
            mob_row = self.db.conn.execute(
                "SELECT aggro, mob_level, consider_text FROM mobs WHERE LOWER(name) IN (LOWER(?), LOWER(?)) LIMIT 1",
                (clean, bare),
            ).fetchone()
            is_aggro = bool(mob_row and mob_row["aggro"]) or (
                self.db.match_roaming_aggro(clean) is not None
            )
            if not is_aggro:
                continue
            if mob_row and mob_row["mob_level"] is not None and int(mob_row["mob_level"]) >= lvl + 4:
                return f"aggressive_high_level_bystander:{clean}"
            if self.bosses is not None:
                danger = self.bosses.compute_mob_danger(
                    bare or clean, area=player_state.get("room_area"), room_key=room_key
                )
                if danger.far_stronger or danger.is_boss_or_hard:
                    return f"aggressive_dangerous_bystander:{clean}"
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
    ) -> Optional[dict[str, Any]]:
        """Find nearest reachable safe room containing huntable mobs (Keep western wing preferred)."""
        cur_key = player_state.get("room_key")
        if not cur_key:
            return None
        cur_area = str(player_state.get("room_area") or "").strip()
        lvl = int(player_state.get("level") or 1)

        # Rooms directly adjacent east of Yigos are Ankheg hazard below threshold level
        forbidden_keys: set[str] = set()
        all_rooms = self.db.conn.execute("SELECT * FROM rooms").fetchall()
        room_map: dict[str, dict[str, Any]] = {str(r["room_key"]): dict(r) for r in all_rooms}
        for r_key, r_data in room_map.items():
            if (
                r_data.get("dangerous")
                or r_data.get("aggro_on_entry")
                or (hasattr(self.db, "is_room_no_combat") and self.db.is_room_no_combat(r_key))
            ):
                forbidden_keys.add(r_key)
                continue
            if self.db.is_yigos_room(r_key) and lvl < self.ankheg_min_level:
                east_ex = self.db.get_room_exit(r_key, "east")
                if east_ex and east_ex.get("to_room_key"):
                    forbidden_keys.add(str(east_ex["to_room_key"]))
            if lvl < self.ankheg_min_level and self.is_keep_eastern_wing_room(r_data):
                forbidden_keys.add(r_key)

        # Collect candidate rooms with mobs from rooms.mobs_seen_json or mob_spawns
        candidate_mobs: dict[str, list[str]] = {}
        for r_key, r_data in room_map.items():
            if r_key == cur_key or r_key in forbidden_keys:
                continue
            if r_data.get("mobs_seen_json"):
                try:
                    raw = json.loads(r_data["mobs_seen_json"])
                    if isinstance(raw, list):
                        for m in raw:
                            cname = clean_mob_name_from_presence(str(m))
                            if cname:
                                candidate_mobs.setdefault(r_key, []).append(cname)
                except json.JSONDecodeError:
                    pass

        spawn_rows = self.db.conn.execute(
            "SELECT mob_name, room_key FROM mob_spawns ORDER BY seen_count DESC"
        ).fetchall()
        for sr in spawn_rows:
            rk_s = str(sr["room_key"])
            if rk_s == cur_key or rk_s in forbidden_keys or rk_s not in room_map:
                continue
            cname = clean_mob_name_from_presence(str(sr["mob_name"]))
            if cname and cname not in candidate_mobs.get(rk_s, []):
                candidate_mobs.setdefault(rk_s, []).append(cname)

        best_choice: Optional[dict[str, Any]] = None
        best_score = -1e9

        for rk_cand, mob_list in candidate_mobs.items():
            r_data = room_map[rk_cand]
            safe_mobs: list[tuple[float, str]] = []
            for mname in mob_list:
                excl, _ = self.is_excluded_mob(mname, player_state, room_key=rk_cand)
                if not excl:
                    safe_mobs.append((self.score_mob_xp_per_min(mname, player_state), mname))
            if not safe_mobs:
                continue

            path = find_shortest_path(
                self.db,
                cur_key,
                rk_cand,
                avoid_dangerous=True,
                char_level=lvl,
                ankheg_min_level=self.ankheg_min_level,
                now_utc=self._now_utc(),
            )
            if not path:
                continue

            # Never traverse a path that steps into forbidden eastern wing / danger rooms
            if any(step_key in forbidden_keys for _, step_key in path):
                continue

            safe_mobs.sort(key=lambda x: (-x[0], x[1]))
            top_xp, top_mob = safe_mobs[0]
            area_cand = str(r_data.get("area") or "")
            if self.area_readiness is not None and area_cand:
                rep = self.area_readiness.evaluate_area_for_mapping(area_cand)
                if not rep.safe:
                    continue
            band_bonus = self._score_area_level_fit(area_cand, lvl)
            if band_bonus <= -400.0:
                continue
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
            score = top_xp + same_area_bonus + keep_west_bonus + band_bonus - (len(path) * 15.0)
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
                    )
                    if p:
                        chosen_path = p
                        chosen_rk = tr["room_key"]
                        break
            if cur_key and target_rooms and not chosen_path:
                continue
            if not target_rooms:
                continue
            score = fit + xp_rate - (len(chosen_path) * 10.0 if chosen_path else 50.0)
            if score > best_score:
                best_score = score
                best_zone = {
                    "action": "relocate_zone",
                    "area": area,
                    "room_key": chosen_rk,
                    "path": chosen_path or [],
                    "score": round(score, 2),
                }
        return best_zone
