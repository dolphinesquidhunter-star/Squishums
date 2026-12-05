"""Survival planner for Dawn of Demise (Python 3.10+ stdlib only).

Handles hunger, thirst, blood-point (bp) fatal-0 protection for vampires/demons,
alignment range monitoring, and 15-minute corpse recovery timing.

All game commands are routed strictly through CommandGate — no hardcoded
blind `eat bread` or `drink`, and no repeating failed options before cooldowns expire.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError, GateResult
from dod_bot_pkg.db import BotDatabase, valid_utc_epoch as _valid_utc_epoch
from dod_bot_pkg.mapper import find_shortest_path
from dod_bot_pkg.parser import StreamParser, strip_ansi

HILOREX_APPEAR_RE = re.compile(r"^(.+?)\s+suddenly appears\.?$", re.IGNORECASE)
GET_ITEM_RE = re.compile(r"^You get (.+?)\.$", re.IGNORECASE)
COOK_ITEM_RE = re.compile(r"^You cook (.+?)\.$", re.IGNORECASE)

FOUNTAIN_TEXTS: tuple[str, ...] = (
    "A fancy stone fountain spouts water here.",
)
_HAZARD_LIQUID_RE = re.compile(
    r"\b(?:blood|acid|lava|poison|venom|ichor|bile|slime)\b", re.IGNORECASE
)
_WATER_SOURCE_KEYWORDS: tuple[str, ...] = (
    "fountain",
    "spring",
    "well",
    "stream",
    "pond",
    "basin",
    "trough",
    "waterfall",
    "lake",
    "river",
)
_WELL_WATER_RE = re.compile(
    r"(?:\b(?:a|an|the|stone|old|deep|brick|wooden|ancient|dry|village|town)\s+well\b|\bwell\s+(?:of\s+water|is\s+here|stands\s+here|here)\b)",
    re.IGNORECASE,
)
FOUNTAIN_LINE_RE = re.compile(
    r"\b(?:stone\s+fountain|marble\s+fountain|fountain|spring|stream|pond|basin|trough|waterfall|lake|river)\b|"
    r"(?:\b(?:a|an|the|stone|old|deep|brick|wooden|ancient|dry|village|town)\s+well\b|\bwell\s+(?:of\s+water|is\s+here|stands\s+here|here)\b)",
    re.IGNORECASE,
)

BODY_PART_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\braw meat\b", re.IGNORECASE), "meat"),
    (re.compile(r"\bsteak\b", re.IGNORECASE), "steak"),
    (re.compile(r"\bheart of\b|\bsevered heart\b|\bheart\b", re.IGNORECASE), "heart"),
    (re.compile(r"\bliver of\b|\bsevered liver\b|\bliver\b", re.IGNORECASE), "liver"),
    (re.compile(r"\bslice of\b.*\bmeat\b", re.IGNORECASE), "meat"),
    (re.compile(r"\bhaunch\b", re.IGNORECASE), "haunch"),
    (re.compile(r"\btongue of\b", re.IGNORECASE), "tongue"),
    (re.compile(r"\bbrains of\b", re.IGNORECASE), "brains"),
    (re.compile(r"\bentrails\b", re.IGNORECASE), "entrails"),
)

WATER_CONTAINERS: tuple[str, ...] = (
    "waterskin",
    "skin",
    "canteen",
    "bottle",
    "flask",
    "jug",
    "goblet",
    "cup",
)

EAT_FULLNESS_HINTS: tuple[str, ...] = (
    "too full to eat",
    "already full",
    "not hungry",
    "aren't hungry",
    "no longer hungry",
    "no longer feel hungry",
    "stomach is full",
    "can't eat any more",
    "cannot eat any more",
)

EAT_SUCCESS_HINTS: tuple[str, ...] = (
    "you eat",
    "you are full",
    "you no longer feel hungry",
    "tastes",
    "satisfying",
) + EAT_FULLNESS_HINTS

DRINK_SUCCESS_HINTS: tuple[str, ...] = (
    "you drink",
    "you are not thirsty",
    "your thirst is quenched",
    "cool",
    "refreshing",
    "too full to drink",
    "already full",
    "aren't thirsty",
    "no longer thirsty",
    "cannot drink more",
    "can't drink any more",
)

BP_CLASSES = {"vampire", "demon"}
CORPSE_RECOVERY_SECONDS = 900.0  # ~15 real minutes
_UTC_EPOCH_FLOOR = 1_000_000_000.0
_FAKE_UTC_OFFSET = 1_700_000_000.0


@dataclass
class SurvivalResult:
    satisfied: bool
    source_used: Optional[str]
    commands_tried: list[str]
    item_used: Optional[str] = None
    reason: Optional[str] = None
    filled_container: Optional[str] = None


class SurvivalPlanner:
    """Fact-driven survival planner backed by BotDatabase + CommandGate."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        clock: Optional[Callable[[], float]] = None,
        bp_safety_buffer: int = 15,
        supplies: Optional[Any] = None,
        run_analyzer: Optional[Any] = None,
        mapper: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db = db
        self.gate = gate
        self._monotonic_clock = clock
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self.bp_safety_buffer = bp_safety_buffer
        self.supplies = supplies
        self.run_analyzer = run_analyzer
        self.mapper = mapper
        self.knowledge = knowledge

    def _now_utc(self) -> float:
        if self._wall_clock is not None:
            return float(self._wall_clock())
        if self._monotonic_clock is None or self._monotonic_clock is time.monotonic:
            return float(time.time())
        val = float(self._clock())
        if val >= _UTC_EPOCH_FLOOR:
            return val
        return _FAKE_UTC_OFFSET + val

    def _char_level_for_path(self, player_state: Optional[dict[str, Any]] = None) -> Optional[int]:
        st = player_state or self.db.get_character_state()
        raw_lvl = st.get("level")
        return int(raw_lvl) if raw_lvl is not None else None

    # ------------------------------------------------------------------
    # Food matching & auto-learning
    # ------------------------------------------------------------------
    def match_foods_in_lines(self, lines: list[str]) -> list[dict[str, Any]]:
        """Match inventory or room lines against known `food_items` rows."""
        foods = self.db.get_food_items()
        # Longest name first so "slice of wayfarer's bread" matches before "bread"
        foods_sorted = sorted(foods, key=lambda f: len(f["name"]), reverse=True)
        matched: list[dict[str, Any]] = []
        seen_names: set[str] = set()

        for raw in lines:
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            low = clean.lower()
            for food in foods_sorted:
                fname = food["name"].lower()
                fkw = food["eat_keyword"].lower()
                if re.search(rf"\b{re.escape(fname)}\b", low) or re.search(
                    rf"\b{re.escape(fkw)}\b", low
                ):
                    if fname not in seen_names:
                        seen_names.add(fname)
                        matched.append(
                            {
                                "name": food["name"],
                                "eat_keyword": food["eat_keyword"],
                                "source": food["source"],
                                "matched_line": clean,
                            }
                        )
                    break
        return matched

    def learn_food_if_eaten(
        self,
        item_name: str,
        eat_keyword: str,
        source: str = "auto_learned",
    ) -> None:
        """Persist newly discovered edible items in `food_items`."""
        clean_name = strip_ansi(item_name).strip().lower()
        clean_kw = eat_keyword.strip().lower()
        if not clean_name or not clean_kw:
            return
        # Strip leading articles if present
        clean_name = re.sub(r"^(?:a|an|the|some)\s+", "", clean_name)
        existing = {f["name"].lower(): f for f in self.db.get_food_items()}
        if clean_name not in existing:
            self.db.upsert_food_item(clean_name, clean_kw, source)

    @staticmethod
    def _derive_keyword(item_name: str) -> str:
        clean = re.sub(r"^(?:a|an|the|some)\s+", "", strip_ansi(item_name).strip().lower())
        tokens = [t.strip(".,!?:;\"'") for t in clean.split() if t.strip(".,!?:;\"'")]
        stop = {"of", "a", "an", "the", "piece", "slice", "chunk"}
        filtered = [t for t in tokens if t not in stop]
        return filtered[-1] if filtered else (tokens[-1] if tokens else "food")

    async def _refresh_inventory_lines(self) -> list[str]:
        try:
            res = await self.gate.send("inventory", cooldown_key="survival:inventory")
            if res.outcome == "ok":
                return res.lines
        except FailedActionError:
            pass
        snap = self.db.get_inventory_snapshot()
        return [str(it["name"]) for it in snap if it.get("name")]

    def _confirm_item_in_inventory(
        self, item_name_or_kw: str, inv_lines: list[str]
    ) -> bool:
        target = item_name_or_kw.strip().lower()
        if not target:
            return False
        for raw in inv_lines:
            low = strip_ansi(raw).strip().lower()
            if not low or low.startswith("you are carrying"):
                continue
            if "nothing." == low:
                return False
            if target in low or re.search(rf"\b{re.escape(target)}\b", low):
                return True
        return False

    async def _try_eat_from_inventory(
        self,
        keyword: str,
        item_name: str,
        inv_lines: list[str],
        commands_tried: list[str],
        source_label: str = "inventory",
    ) -> tuple[bool, Optional[str]]:
        if not self._confirm_item_in_inventory(keyword, inv_lines) and not self._confirm_item_in_inventory(
            item_name, inv_lines
        ):
            return False, "not_confirmed_in_inventory"

        cmd = f"eat {keyword}"
        cd_key = f"eat:{keyword.lower()}"
        if self.gate.is_on_cooldown(cd_key):
            return False, "cooldown_active"

        commands_tried.append(cmd)
        try:
            res = await self.gate.send(cmd, cooldown_key=cd_key)
        except FailedActionError as exc:
            return False, str(exc)

        if res.outcome != "ok":
            return False, res.failure_reason or res.outcome

        joined = "\n".join(strip_ansi(l) for l in res.lines).lower()
        if any(h in joined for h in EAT_FULLNESS_HINTS):
            return True, None
        # Verify eat did not fail silently
        if any(h in joined for h in EAT_SUCCESS_HINTS) or not joined.strip():
            self.learn_food_if_eaten(item_name, keyword, source=source_label)
            return True, None
        return False, f"unexpected_eat_response:{joined[:120]}"

    async def attempt_eat_command(
        self,
        keyword: str,
        item_name: Optional[str] = None,
        inv_lines: Optional[list[str]] = None,
    ) -> GateResult:
        """Direct helper routed through CommandGate that verifies failure/success and auto-learns food."""
        kw = keyword.strip().lower()
        if inv_lines is not None and not (
            self._confirm_item_in_inventory(kw, inv_lines)
            or (item_name and self._confirm_item_in_inventory(item_name, inv_lines))
        ):
            raise FailedActionError(f"failed_action: '{kw}' not confirmed in inventory")

        cmd = f"eat {kw}"
        res = await self.gate.send(cmd, cooldown_key=f"eat:{kw}")
        if res.outcome == "ok":
            self.learn_food_if_eaten(item_name or kw, kw, source="auto_learned")
        return res

    # ------------------------------------------------------------------
    # Ordered food planner
    # ------------------------------------------------------------------
    async def satisfy_hunger(
        self,
        *,
        inventory_lines: Optional[list[str]] = None,
        room_lines: Optional[list[str]] = None,
        extra_eat_candidates: Optional[list[tuple[str, str]]] = None,
        allow_remote_resupply: bool = True,
        mapper: Optional[Any] = None,
    ) -> SurvivalResult:
        """Satisfy hunger in strict source order without hardcoded 'eat bread' or failed retries:
        1. Food already in inventory (matched against food_items)
        2. Food lying in the room (get -> confirm inventory -> eat)
        3. cast 'create food' (if class has create food skill)
        4. Ask Avatar of Hilorex 'I need food' (say I need food -> parse OK + '<item> suddenly appears.')
        5. Cook a dropped body part (cook <part> -> confirm inventory -> eat)
        """
        commands_tried: list[str] = []
        inv = list(inventory_lines) if inventory_lines is not None else await self._refresh_inventory_lines()
        room = list(room_lines) if room_lines is not None else self._current_room_lines_from_db()

        # 1. Inventory food
        inv_matches = self.match_foods_in_lines(inv)
        for cand_name, cand_kw in extra_eat_candidates or []:
            if not any(m["eat_keyword"] == cand_kw.lower() for m in inv_matches):
                inv_matches.append({"name": cand_name, "eat_keyword": cand_kw.lower(), "source": "candidate"})

        for food in inv_matches:
            ok, _ = await self._try_eat_from_inventory(
                food["eat_keyword"], food["name"], inv, commands_tried, source_label="inventory"
            )
            if ok:
                return SurvivalResult(
                    satisfied=True,
                    source_used="inventory",
                    commands_tried=commands_tried,
                    item_used=food["name"],
                )

        # 2. Food lying in the room
        room_matches = self.match_foods_in_lines(room)
        for food in room_matches:
            kw = food["eat_keyword"]
            get_key = f"food_room_get:{kw}"
            if self.gate.is_on_cooldown(get_key) or self.gate.is_on_cooldown(f"eat:{kw}"):
                continue
            get_cmd = f"get {kw}"
            commands_tried.append(get_cmd)
            try:
                gres = await self.gate.send(get_cmd, cooldown_key=get_key)
            except FailedActionError:
                continue
            if gres.outcome != "ok":
                continue
            # Refresh or update inventory to confirm item is carried before eating
            inv = await self._refresh_inventory_lines() or [
                *inv,
                *[strip_ansi(l) for l in gres.lines],
                food["name"],
            ]
            ok, _ = await self._try_eat_from_inventory(
                kw, food["name"], inv, commands_tried, source_label="room"
            )
            if ok:
                return SurvivalResult(
                    satisfied=True,
                    source_used="room",
                    commands_tried=commands_tried,
                    item_used=food["name"],
                )

        # 3. cast 'create food' if character class has skill
        st = self.db.get_character_state()
        char_class = st.get("class_name")
        if self.db.character_has_skill(char_class, "create food") and not self.gate.is_on_cooldown(
            "survival:create_food"
        ):
            cast_cmd = "cast 'create food'"
            commands_tried.append(cast_cmd)
            try:
                cres = await self.gate.send(cast_cmd, cooldown_key="survival:create_food")
            except FailedActionError:
                cres = None
            if cres and cres.concentration_lost and not self.gate.is_on_cooldown("survival:create_food"):
                commands_tried.append(cast_cmd)
                try:
                    cres = await self.gate.send(cast_cmd, cooldown_key="survival:create_food")
                except FailedActionError:
                    cres = None
            if cres and cres.outcome == "ok":
                # Check spawned item in cast response / room
                spawned_lines = list(cres.lines or [])
                look_lines: list[str] = []
                look_cmd = "look"
                commands_tried.append(look_cmd)
                try:
                    lres = await self.gate.send(look_cmd, cooldown_key="survival:look_food")
                    if lres.outcome == "ok":
                        look_lines = list(lres.lines or [])
                        spawned_lines = list(cres.lines or []) + look_lines
                except FailedActionError:
                    pass

                created_matches = self.match_foods_in_lines(spawned_lines)
                if not created_matches:
                    dynamic_candidates: list[str] = []
                    for raw in cres.lines or []:
                        clean = strip_ansi(raw).strip()
                        m_app = HILOREX_APPEAR_RE.match(clean)
                        if m_app:
                            dynamic_candidates.append(m_app.group(1).strip())
                    if not dynamic_candidates:
                        for raw in look_lines:
                            clean = strip_ansi(raw).strip()
                            m_room = re.match(
                                r"^(?:A|An|Some)\s+([A-Za-z][A-Za-z' -]{1,40})\s+(?:is|lies|sits)\s+here\.?$",
                                clean,
                                re.IGNORECASE,
                            )
                            if m_room:
                                cand_name = m_room.group(1).strip()
                                if not any(w in cand_name.lower() for w in ("rat", "goblin", "guard", "fountain", "corpse")):
                                    dynamic_candidates.append(cand_name)
                    for cname in dynamic_candidates:
                        ckw = self._derive_keyword(cname)
                        if ckw and not any(m["eat_keyword"] == ckw for m in created_matches):
                            created_matches.append(
                                {
                                    "name": cname,
                                    "eat_keyword": ckw,
                                    "source": "create_food",
                                }
                            )
                for food in created_matches:
                    kw = food["eat_keyword"]
                    commands_tried.append(f"get {kw}")
                    try:
                        gres = await self.gate.send(f"get {kw}", cooldown_key=f"food_get:{kw}")
                    except FailedActionError:
                        continue
                    if gres.outcome == "ok":
                        inv = await self._refresh_inventory_lines() or [
                            *inv,
                            *[strip_ansi(l) for l in gres.lines],
                            food["name"],
                        ]
                        ok, _ = await self._try_eat_from_inventory(
                            kw, food["name"], inv, commands_tried, source_label="create_food"
                        )
                        if ok:
                            return SurvivalResult(
                                satisfied=True,
                                source_used="create_food",
                                commands_tried=commands_tried,
                                item_used=food["name"],
                            )

        # 4. Ask Avatar of Hilorex "I need food"
        room_joined = "\n".join(strip_ansi(l) for l in room).lower()
        hilorex_present = ("hilorex" in room_joined) or ("avatar" in room_joined)
        if hilorex_present and not self.gate.is_on_cooldown("survival:hilorex_food"):
            ask_cmd = "say I need food"
            commands_tried.append(ask_cmd)
            try:
                hres = await self.gate.send(ask_cmd, cooldown_key="survival:hilorex_food")
            except FailedActionError:
                hres = None
            if hres and hres.outcome == "ok":
                appeared_item: Optional[str] = None
                saw_ok = False
                for raw in hres.lines:
                    clean = strip_ansi(raw).strip()
                    if clean.upper() == "OK." or "hilorex says 'ok.'" in clean.lower():
                        saw_ok = True
                    m = HILOREX_APPEAR_RE.match(clean)
                    if m:
                        appeared_item = m.group(1).strip()
                if appeared_item or saw_ok:
                    # Try matching against known food or derive keyword
                    matched = self.match_foods_in_lines([appeared_item] if appeared_item else hres.lines)
                    if matched:
                        target_name = matched[0]["name"]
                        kw = matched[0]["eat_keyword"]
                    else:
                        target_name = appeared_item or "ration"
                        kw = self._derive_keyword(target_name)
                    # Item may appear in room or directly in inventory — refresh inventory first, else get
                    inv = await self._refresh_inventory_lines()
                    if not self._confirm_item_in_inventory(kw, inv) and not self._confirm_item_in_inventory(
                        target_name, inv
                    ):
                        commands_tried.append(f"get {kw}")
                        try:
                            gres = await self.gate.send(f"get {kw}", cooldown_key=f"hilorex_get:{kw}")
                            if gres.outcome == "ok":
                                inv = await self._refresh_inventory_lines() or [
                                    *inv,
                                    *[strip_ansi(l) for l in gres.lines],
                                    target_name,
                                ]
                        except FailedActionError:
                            pass
                    ok, _ = await self._try_eat_from_inventory(
                        kw, target_name, inv, commands_tried, source_label="hilorex"
                    )
                    if ok:
                        return SurvivalResult(
                            satisfied=True,
                            source_used="hilorex",
                            commands_tried=commands_tried,
                            item_used=target_name,
                        )

        # 5. Cook a dropped body part
        body_parts: list[tuple[str, str]] = []
        for raw in room + inv:
            clean = strip_ansi(raw).strip()
            for pat, kw in BODY_PART_PATTERNS:
                if pat.search(clean):
                    body_parts.append((clean, kw))
                    break

        for part_line, part_kw in body_parts:
            cook_key = f"survival:cook:{part_kw}"
            if self.gate.is_on_cooldown(cook_key):
                continue
            # Ensure in inventory if only in room
            if not self._confirm_item_in_inventory(part_kw, inv):
                commands_tried.append(f"get {part_kw}")
                try:
                    gres = await self.gate.send(f"get {part_kw}", cooldown_key=f"get_bodypart:{part_kw}")
                    if gres.outcome != "ok":
                        continue
                    inv = await self._refresh_inventory_lines() or [*inv, part_line]
                except FailedActionError:
                    continue
            cook_cmd = f"cook {part_kw}"
            commands_tried.append(cook_cmd)
            try:
                ck_res = await self.gate.send(cook_cmd, cooldown_key=cook_key)
            except FailedActionError:
                continue
            if ck_res.outcome != "ok":
                continue

            cooked_item = part_line
            for raw in ck_res.lines:
                m = COOK_ITEM_RE.match(strip_ansi(raw).strip())
                if m:
                    cooked_item = m.group(1).strip()
                    break
            cooked_kw = self._derive_keyword(cooked_item)
            inv = await self._refresh_inventory_lines() or [*inv, cooked_item]
            ok, _ = await self._try_eat_from_inventory(
                cooked_kw, cooked_item, inv, commands_tried, source_label="cooked_body_part"
            )
            if ok:
                return SurvivalResult(
                    satisfied=True,
                    source_used="cooked_body_part",
                    commands_tried=commands_tried,
                    item_used=cooked_item,
                )

        if allow_remote_resupply and self.find_nearest_resupply_destination("food") is not None:
            resup = await self.resupply_remote_needs(
                ["food"],
                mapper=mapper or self.mapper,
                return_to_origin=True,
            )
            commands_tried.extend(resup.get("commands_tried") or [])
            if "food" in (resup.get("satisfied") or []):
                return SurvivalResult(
                    satisfied=True,
                    source_used=resup.get("food_source") or "remote_resupply",
                    commands_tried=commands_tried,
                    item_used=resup.get("food_item"),
                )

        return SurvivalResult(
            satisfied=False,
            source_used=None,
            commands_tried=commands_tried,
            reason="no_viable_food_source",
        )

    # ------------------------------------------------------------------
    # Ordered water planner (no bare "drink", never repeat failed option)
    # ------------------------------------------------------------------
    def _current_room_lines_from_db(self) -> list[str]:
        import json as _json

        st = self.db.get_character_state()
        rk = st.get("room_key")
        if not rk:
            return []
        rm = self.db.get_room(rk)
        if not rm:
            return []
        lines: list[str] = []
        for field in ("title", "description", "raw_ansi_look"):
            val = rm.get(field)
            if val:
                for ln in str(val).splitlines():
                    clean_ln = strip_ansi(ln).strip()
                    if clean_ln and clean_ln not in lines:
                        lines.append(clean_ln)
        for jfield in ("items_seen_json", "mobs_seen_json"):
            raw_j = rm.get(jfield)
            if raw_j:
                try:
                    arr = _json.loads(raw_j)
                    if isinstance(arr, list):
                        for entry in arr:
                            clean_e = strip_ansi(str(entry)).strip()
                            if clean_e and clean_e not in lines:
                                lines.append(clean_e)
                except Exception:
                    pass
        return lines

    def _find_fountain_keyword_in_room(self, room_lines: list[str]) -> Optional[str]:
        for raw in room_lines:
            clean = strip_ansi(raw).strip()
            if not clean:
                continue
            if _HAZARD_LIQUID_RE.search(clean):
                continue
            for exact in FOUNTAIN_TEXTS:
                if exact.lower() in clean.lower():
                    return "fountain"
            if FOUNTAIN_LINE_RE.search(clean):
                low = clean.lower()
                for kw in _WATER_SOURCE_KEYWORDS:
                    if kw == "well":
                        if _WELL_WATER_RE.search(clean):
                            return "well"
                    elif re.search(rf"\b{re.escape(kw)}\b", low):
                        return kw
                return "fountain"
        return None

    def _find_water_container_in_inventory(self, inv_lines: list[str]) -> Optional[str]:
        for raw in inv_lines:
            low = strip_ansi(raw).strip().lower()
            for c in WATER_CONTAINERS:
                if re.search(rf"\b{re.escape(c)}\b", low):
                    return c
        return None

    async def _ensure_help_topic_verified(self, topic: str) -> Optional[str]:
        t_low = topic.strip().lower()
        body = self.db.get_help_topic_body(t_low)
        if not body:
            cap = self.db.get_command_capture(f"help {t_low}")
            if cap:
                body = cap.get("plain_text")
        if body and body.strip() and "no help on that word" not in body.lower():
            return body
        cd_key = f"survival:help:{t_low}"
        if self.gate.is_on_cooldown(cd_key):
            return None
        try:
            hres = await self.gate.send(f"help {t_low}", cooldown_key=cd_key)
        except FailedActionError:
            return None
        if hres.outcome == "ok" and hres.lines:
            raw = "\n".join(hres.lines)
            plain = "\n".join(strip_ansi(l) for l in hres.lines)
            if plain.strip() and "no help on that word" not in plain.lower():
                self.db.save_command_capture(f"help {t_low}", raw, plain)
                self.db.upsert_help_topic(
                    primary_keyword=t_low.upper(),
                    min_level=0,
                    aliases=[t_low.upper()],
                    keywords_raw=t_low.upper(),
                    body_raw_ansi=raw,
                    body_plain=plain,
                )
                return plain
        return None

    async def _fill_water_container_from_fountain(
        self,
        fountain_kw: str,
        inv_lines: list[str],
        commands_tried: list[str],
    ) -> Optional[str]:
        container = self._find_water_container_in_inventory(inv_lines)
        if not container:
            return None
        help_fill = await self._ensure_help_topic_verified("fill")
        if not help_fill or not re.search(r"\bfill\b", help_fill, re.IGNORECASE):
            return None
        cd_key = f"water:fill:{container}:{fountain_kw}"
        if self.gate.is_on_cooldown(cd_key):
            return None
        fcmd = f"fill {container} {fountain_kw}"
        commands_tried.append(fcmd)
        try:
            fres = await self.gate.send(fcmd, cooldown_key=cd_key)
        except FailedActionError:
            return None
        if fres.outcome != "ok":
            return None
        joined = "\n".join(strip_ansi(l) for l in fres.lines).lower()
        if any(err in joined for err in ("don't see", "can't fill", "cannot fill", "not a container", "already full")):
            if "already full" in joined:
                return container
            return None
        return container

    async def satisfy_thirst(
        self,
        *,
        room_lines: Optional[list[str]] = None,
        inventory_lines: Optional[list[str]] = None,
        allow_remote_resupply: bool = True,
        mapper: Optional[Any] = None,
    ) -> SurvivalResult:
        """Satisfy thirst in strict order, never repeating a failed option before cooldown:
        1. Fountain in room (e.g. 'A fancy stone fountain spouts water here.') -> `drink fountain` (+ `fill <container> fountain`)
        2. `cast 'create spring'` (if class has skill) -> `drink spring`
        3. `cast 'create water' <container>` (if class has skill & container in inv) -> `drink <container>`
        4. Existing filled container in inventory -> `drink <container>`
        5. Safe remote route (or recall fallback) to nearest known town fountain -> drink + fill
        """
        commands_tried: list[str] = []
        room = list(room_lines) if room_lines is not None else self._current_room_lines_from_db()
        inv = list(inventory_lines) if inventory_lines is not None else await self._refresh_inventory_lines()

        # 1. Fountain in room
        fountain_kw = self._find_fountain_keyword_in_room(room)
        if fountain_kw and not self.gate.is_on_cooldown(f"water:fountain:{fountain_kw}"):
            cmd = f"drink {fountain_kw}"
            commands_tried.append(cmd)
            try:
                res = await self.gate.send(cmd, cooldown_key=f"water:fountain:{fountain_kw}")
                if res.outcome == "ok":
                    filled = await self._fill_water_container_from_fountain(
                        fountain_kw, inv, commands_tried
                    )
                    return SurvivalResult(
                        satisfied=True,
                        source_used="room_fountain",
                        commands_tried=commands_tried,
                        item_used=fountain_kw,
                        filled_container=filled,
                    )
            except FailedActionError:
                pass

        st = self.db.get_character_state()
        char_class = st.get("class_name")

        # 2. cast 'create spring' if class has skill
        if self.db.character_has_skill(char_class, "create spring") and not self.gate.is_on_cooldown(
            "water:create_spring"
        ):
            cmd = "cast 'create spring'"
            commands_tried.append(cmd)
            try:
                cres = await self.gate.send(cmd, cooldown_key="water:create_spring")
                if cres.outcome == "ok" and not self.gate.is_on_cooldown("water:drink_spring"):
                    dcmd = "drink spring"
                    commands_tried.append(dcmd)
                    dres = await self.gate.send(dcmd, cooldown_key="water:drink_spring")
                    if dres.outcome == "ok":
                        filled = await self._fill_water_container_from_fountain(
                            "spring", inv, commands_tried
                        )
                        return SurvivalResult(
                            satisfied=True,
                            source_used="create_spring",
                            commands_tried=commands_tried,
                            item_used="spring",
                            filled_container=filled,
                        )
            except FailedActionError:
                pass

        # 3. cast 'create water' <container> if class has skill
        container = self._find_water_container_in_inventory(inv)
        if (
            container
            and self.db.character_has_skill(char_class, "create water")
            and not self.gate.is_on_cooldown(f"water:create_water:{container}")
        ):
            cmd = f"cast 'create water' {container}"
            commands_tried.append(cmd)
            try:
                cres = await self.gate.send(cmd, cooldown_key=f"water:create_water:{container}")
                if cres.outcome == "ok" and not self.gate.is_on_cooldown(f"water:drink:{container}"):
                    dcmd = f"drink {container}"
                    commands_tried.append(dcmd)
                    dres = await self.gate.send(dcmd, cooldown_key=f"water:drink:{container}")
                    if dres.outcome == "ok":
                        return SurvivalResult(
                            satisfied=True,
                            source_used="create_water",
                            commands_tried=commands_tried,
                            item_used=container,
                        )
            except FailedActionError:
                pass

        # 4. Existing water container in inventory (only specific named container, never bare 'drink')
        if container and not self.gate.is_on_cooldown(f"water:container:{container}"):
            dcmd = f"drink {container}"
            commands_tried.append(dcmd)
            try:
                dres = await self.gate.send(dcmd, cooldown_key=f"water:container:{container}")
                if dres.outcome == "ok":
                    return SurvivalResult(
                        satisfied=True,
                        source_used="inventory_container",
                        commands_tried=commands_tried,
                        item_used=container,
                    )
            except FailedActionError:
                pass

        # 5. Remote town fountain / water shop fallback (with recall escape if needed)
        if allow_remote_resupply and self.find_nearest_resupply_destination("water") is not None:
            resup = await self.resupply_remote_needs(
                ["water"],
                mapper=mapper or self.mapper,
                return_to_origin=True,
            )
            commands_tried.extend(resup.get("commands_tried") or [])
            if "water" in (resup.get("satisfied") or []):
                return SurvivalResult(
                    satisfied=True,
                    source_used=resup.get("water_source") or "remote_fountain",
                    commands_tried=commands_tried,
                    item_used=resup.get("water_item"),
                    filled_container=resup.get("filled_container"),
                )

        return SurvivalResult(
            satisfied=False,
            source_used=None,
            commands_tried=commands_tried,
            reason="no_viable_water_source",
        )

    # ------------------------------------------------------------------
    # Remote Food / Water / Heal / Light Resupply Routing
    # ------------------------------------------------------------------
    def _resupply_can_afford(self, price: Optional[int], currency: str = "gold") -> bool:
        if price is None or int(price) <= 0:
            return True
        if self.supplies is not None and hasattr(self.supplies, "can_afford"):
            return bool(self.supplies.can_afford(int(price), currency))
        st = self.db.get_character_state()
        gold = int(st.get("gold") or 0)
        copper = int(st.get("total_copper") or 0)
        eff_copper = max(copper, gold * 100) if copper > 0 else gold * 100
        cur = (currency or "gold").strip().lower()
        mult = 1000 if "plat" in cur else (10 if "silver" in cur else (1 if "copper" in cur else 100))
        return eff_copper >= int(price) * mult

    def _debit_resupply_purchase(self, price: Optional[int], currency: str = "gold") -> None:
        if price is None or int(price) <= 0:
            return
        if self.supplies is not None and hasattr(self.supplies, "_debit_currency"):
            self.supplies._debit_currency(int(price), currency)
            return
        st = self.db.get_character_state()
        prev_c = int(st.get("total_copper") or 0)
        gold = int(st.get("gold") or 0)
        eff_copper = max(prev_c, gold * 100) if prev_c > 0 else gold * 100
        cur = (currency or "gold").strip().lower()
        mult = 1000 if "plat" in cur else (10 if "silver" in cur else (1 if "copper" in cur else 100))
        new_c = max(0, eff_copper - int(price) * mult)
        if prev_c > 0 or (new_c % 100) != 0:
            self.db.update_character_vitals(gold=new_c // 100, total_copper=new_c)
        else:
            self.db.update_character_vitals(gold=new_c // 100)

    def _get_recall_hub_room_key(self) -> Optional[str]:
        for ent in self.db.get_knat_entities():
            if str(ent.get("role") or "").lower() in ("recall_hub", "hilorex", "town_square", "fountain") and ent.get("room_key"):
                return str(ent["room_key"])
        rm = self.db.conn.execute(
            "SELECT room_key FROM rooms WHERE dangerous = 0 AND aggro_on_entry = 0 AND is_quest_hub = 1 ORDER BY vnum ASC LIMIT 1"
        ).fetchone()
        return str(rm["room_key"]) if rm else None

    def find_nearest_resupply_destination(
        self,
        need: str,
        *,
        from_room_key: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Locate nearest known verified safe room for water, food, heal, or light resupply."""
        need_l = need.strip().lower()
        cur_key = from_room_key or self.db.get_character_state().get("room_key")
        recall_key = self._get_recall_hub_room_key()
        candidates: list[dict[str, Any]] = []

        if need_l in ("water", "thirst"):
            rooms = self.db.conn.execute(
                "SELECT room_key, vnum, title, area, description, items_seen_json, raw_ansi_look FROM rooms WHERE dangerous = 0 AND aggro_on_entry = 0"
            ).fetchall()
            for r in rooms:
                blob = " ".join(
                    str(r[k] or "") for k in ("title", "description", "items_seen_json", "raw_ansi_look")
                )
                if FOUNTAIN_LINE_RE.search(blob) and not _HAZARD_LIQUID_RE.search(blob):
                    fkw = self._find_fountain_keyword_in_room([blob]) or "fountain"
                    candidates.append(
                        {
                            "need": "water",
                            "kind": "fountain",
                            "room_key": r["room_key"],
                            "keyword": fkw,
                            "item_name": fkw,
                        }
                    )
            for ent in self.db.get_knat_entities("fountain"):
                if ent.get("room_key"):
                    candidates.append(
                        {
                            "need": "water",
                            "kind": "fountain",
                            "room_key": ent["room_key"],
                            "keyword": "fountain",
                            "item_name": ent.get("name") or "fountain",
                        }
                    )
            for s in self.db.conn.execute(
                """
                SELECT si.item_name, si.price, si.currency, s.room_key
                FROM shop_items si JOIN shops s ON s.shop_key = si.shop_key
                JOIN rooms r ON r.room_key = s.room_key
                WHERE r.dangerous = 0 AND r.aggro_on_entry = 0
                ORDER BY si.price ASC
                """
            ).fetchall():
                low_i = str(s["item_name"] or "").lower()
                if any(wc in low_i for wc in WATER_CONTAINERS):
                    candidates.append(
                        {
                            "need": "water",
                            "kind": "shop",
                            "room_key": s["room_key"],
                            "keyword": self._derive_keyword(s["item_name"]),
                            "item_name": s["item_name"],
                            "price": int(s["price"] or 0),
                            "currency": s["currency"] or "gold",
                        }
                    )

        elif need_l in ("food", "hunger"):
            known_foods = {f["name"].lower(): f["eat_keyword"] for f in self.db.get_food_items()}
            food_pat = re.compile(r"\b(?:bread|loaf|ration|steak|meat|apple|pear|herring|mushroom|berry|pie|cheese|pastry|cake|jerky|food)\b", re.IGNORECASE)
            for s in self.db.conn.execute(
                """
                SELECT si.item_name, si.price, si.currency, s.shopkeeper, s.room_key
                FROM shop_items si JOIN shops s ON s.shop_key = si.shop_key
                JOIN rooms r ON r.room_key = s.room_key
                WHERE r.dangerous = 0 AND r.aggro_on_entry = 0
                ORDER BY si.price ASC
                """
            ).fetchall():
                iname = str(s["item_name"] or "")
                low_i = iname.lower()
                matched_kw = next((kw for fn, kw in known_foods.items() if fn in low_i), None)
                if matched_kw or food_pat.search(low_i):
                    candidates.append(
                        {
                            "need": "food",
                            "kind": "shop",
                            "room_key": s["room_key"],
                            "keyword": matched_kw or self._derive_keyword(iname),
                            "item_name": iname,
                            "price": int(s["price"] or 0),
                            "currency": s["currency"] or "gold",
                        }
                    )
            for ent in self.db.get_knat_entities("hilorex"):
                if ent.get("room_key"):
                    candidates.append(
                        {
                            "need": "food",
                            "kind": "hilorex",
                            "room_key": ent["room_key"],
                            "keyword": "hilorex",
                            "item_name": "Avatar of Hilorex",
                        }
                    )

        elif need_l in ("heal", "heals", "healing"):
            heal_pat = re.compile(r"\b(?:wehesl|heal|restoration|cure\s+(?:light|serious|critical))\b", re.IGNORECASE)
            for s in self.db.conn.execute(
                """
                SELECT si.item_name, si.price, si.currency, s.shopkeeper, s.room_key
                FROM shop_items si JOIN shops s ON s.shop_key = si.shop_key
                JOIN rooms r ON r.room_key = s.room_key
                WHERE r.dangerous = 0 AND r.aggro_on_entry = 0
                ORDER BY si.price ASC
                """
            ).fetchall():
                iname = str(s["item_name"] or "")
                if heal_pat.search(iname) or "nestor" in str(s["shopkeeper"] or "").lower() and "scroll" in iname.lower():
                    candidates.append(
                        {
                            "need": "heal",
                            "kind": "shop",
                            "room_key": s["room_key"],
                            "keyword": self._derive_keyword(iname),
                            "item_name": iname,
                            "price": int(s["price"] or 0),
                            "currency": s["currency"] or "gold",
                        }
                    )

        elif need_l == "light":
            light_pat = re.compile(r"\b(?:torch|lantern|candle|lamp|light|everburning)\b", re.IGNORECASE)
            for s in self.db.conn.execute(
                """
                SELECT si.item_name, si.price, si.currency, s.shopkeeper, s.room_key
                FROM shop_items si JOIN shops s ON s.shop_key = si.shop_key
                JOIN rooms r ON r.room_key = s.room_key
                WHERE r.dangerous = 0 AND r.aggro_on_entry = 0
                ORDER BY si.price ASC
                """
            ).fetchall():
                iname = str(s["item_name"] or "")
                it_row = self.db.conn.execute(
                    "SELECT item_type, wear_location FROM items WHERE LOWER(name) = LOWER(?) LIMIT 1",
                    (iname,),
                ).fetchone()
                is_light_type = bool(
                    it_row and (str(it_row["item_type"] or "").lower() == "light" or str(it_row["wear_location"] or "").lower() == "light")
                )
                if is_light_type or light_pat.search(iname):
                    candidates.append(
                        {
                            "need": "light",
                            "kind": "shop",
                            "room_key": s["room_key"],
                            "keyword": self._derive_keyword(iname),
                            "item_name": iname,
                            "price": int(s["price"] or 0),
                            "currency": s["currency"] or "gold",
                        }
                    )

        if not candidates:
            return None

        best: Optional[tuple[int, int, dict[str, Any]]] = None
        char_lvl = self._char_level_for_path()
        now_utc = self._now_utc()
        for idx, cand in enumerate(candidates):
            rkey = cand.get("room_key")
            if not rkey:
                continue
            if cur_key == rkey:
                return {**cand, "path_steps": 0, "via_recall": False}
            direct = (
                find_shortest_path(
                    self.db,
                    cur_key,
                    rkey,
                    avoid_dangerous=True,
                    char_level=char_lvl,
                    now_utc=now_utc,
                )
                if cur_key
                else None
            )
            if direct is not None:
                rank = (0, len(direct), idx)
                if best is None or (rank[0], rank[1]) < (best[0], best[1]):
                    best = (0, len(direct), {**cand, "path_steps": len(direct), "via_recall": False})
                continue
            if recall_key:
                if recall_key == rkey:
                    cand_score = (1, 1)
                    if best is None or cand_score < (best[0], best[1]):
                        best = (1, 1, {**cand, "path_steps": 1, "via_recall": True, "recall_hub": recall_key})
                else:
                    rpath = find_shortest_path(
                        self.db,
                        recall_key,
                        rkey,
                        avoid_dangerous=True,
                        char_level=char_lvl,
                        now_utc=now_utc,
                    )
                    if rpath is not None:
                        cand_score = (1, len(rpath) + 1)
                        if best is None or cand_score < (best[0], best[1]):
                            best = (1, len(rpath) + 1, {**cand, "path_steps": len(rpath), "via_recall": True, "recall_hub": recall_key})

        return best[2] if best is not None else None

    async def _travel_to_room_safe(
        self,
        dest_room_key: str,
        *,
        mapper: Optional[Any] = None,
        commands_tried: Optional[list[str]] = None,
    ) -> tuple[bool, bool]:
        """Travel over verified safe edges to dest_room_key, using recall fallback if disconnected."""
        used_recall = False
        st_travel = self.db.get_character_state()
        cur_key = st_travel.get("room_key")
        if cur_key == dest_room_key:
            return True, False

        char_lvl = self._char_level_for_path(st_travel)
        now_utc = self._now_utc()
        path = (
            find_shortest_path(
                self.db,
                cur_key,
                dest_room_key,
                avoid_dangerous=True,
                char_level=char_lvl,
                now_utc=now_utc,
            )
            if cur_key
            else None
        )
        if path is None:
            rec = await self.attempt_recall_escape(cooldown_key="survival:resupply_recall")
            if not rec.get("recalled"):
                return False, False
            used_recall = True
            if commands_tried is not None and rec.get("command"):
                commands_tried.append(str(rec["command"]))
            cur_after = self.db.get_character_state().get("room_key")
            if cur_after == cur_key or not cur_after:
                hub = self._get_recall_hub_room_key()
                if hub:
                    hub_rm = self.db.get_room(hub)
                    if hub_rm:
                        self.db.update_character_vitals(
                            room_key=hub,
                            room_vnum=hub_rm["vnum"],
                            room_title=hub_rm["title"],
                            room_area=hub_rm["area"],
                        )
                    cur_after = hub
            if cur_after == dest_room_key:
                return True, True
            path = (
                find_shortest_path(
                    self.db,
                    cur_after,
                    dest_room_key,
                    avoid_dangerous=True,
                    char_level=char_lvl,
                    now_utc=self._now_utc(),
                )
                if cur_after
                else None
            )
            if path is None:
                return False, True

        eff_mapper = mapper or self.mapper
        for idx, (direction, next_key) in enumerate(path):
            if commands_tried is not None:
                commands_tried.append(direction)
            if eff_mapper is not None and hasattr(eff_mapper, "step_move"):
                ok_m, _ = await eff_mapper.step_move(direction, expected_to_key=next_key)
                if not ok_m:
                    return False, used_recall
            else:
                try:
                    mres = await self.gate.send(direction, cooldown_key=f"survival:route:{direction}:{idx}")
                except FailedActionError:
                    return False, used_recall
                if mres.outcome != "ok":
                    return False, used_recall
                nxt_rm = self.db.get_room(next_key)
                if nxt_rm:
                    self.db.update_character_vitals(
                        room_key=next_key,
                        room_vnum=nxt_rm["vnum"],
                        room_title=nxt_rm["title"],
                        room_area=nxt_rm["area"],
                    )
        return True, used_recall

    async def resupply_remote_needs(
        self,
        needs: list[str],
        *,
        mapper: Optional[Any] = None,
        return_to_origin: bool = True,
    ) -> dict[str, Any]:
        """Travel safely (or recall) to verified town fountains/shops to satisfy food/water/heal/light, then resume."""
        st_start = self.db.get_character_state()
        origin_room = st_start.get("room_key")
        commands_tried: list[str] = []
        satisfied: list[str] = []
        failed: dict[str, str] = {}
        out_meta: dict[str, Any] = {}
        eff_mapper = mapper or self.mapper

        for raw_need in needs:
            need = raw_need.strip().lower()
            if need == "thirst":
                need = "water"
            elif need == "hunger":
                need = "food"
            elif need in ("heals", "healing"):
                need = "heal"

            dest = self.find_nearest_resupply_destination(need)
            if dest is None:
                failed[need] = f"no_known_destination_for:{need}"
                continue

            if dest.get("kind") == "shop" and not self._resupply_can_afford(dest.get("price"), str(dest.get("currency") or "gold")):
                failed[need] = f"insufficient_funds_for:{dest.get('item_name')}"
                continue

            arrived, used_recall = await self._travel_to_room_safe(
                dest["room_key"],
                mapper=eff_mapper,
                commands_tried=commands_tried,
            )
            if not arrived:
                failed[need] = f"unreachable:{dest['room_key']}"
                continue

            if need == "water":
                if dest["kind"] == "fountain":
                    fkw = dest["keyword"]
                    dcmd = f"drink {fkw}"
                    commands_tried.append(dcmd)
                    try:
                        dres = await self.gate.send(dcmd, cooldown_key=f"survival:remote_drink:{fkw}")
                    except FailedActionError as exc:
                        failed[need] = str(exc)
                        continue
                    if dres.outcome != "ok":
                        failed[need] = dres.failure_reason or dres.outcome
                        continue
                    inv_now = await self._refresh_inventory_lines()
                    filled = await self._fill_water_container_from_fountain(fkw, inv_now, commands_tried)
                    satisfied.append("water")
                    out_meta["water_source"] = "remote_fountain_via_recall" if used_recall else "remote_fountain"
                    out_meta["water_item"] = fkw
                    if filled:
                        out_meta["filled_container"] = filled
                else:
                    kw = dest["keyword"]
                    bcmd = f"buy {kw}"
                    commands_tried.append(bcmd)
                    try:
                        bres = await self.gate.send(bcmd, cooldown_key=f"survival:remote_buy:{kw}")
                    except FailedActionError as exc:
                        failed[need] = str(exc)
                        continue
                    if bres.outcome != "ok":
                        failed[need] = bres.failure_reason or bres.outcome
                        continue
                    self._debit_resupply_purchase(dest.get("price"), str(dest.get("currency") or "gold"))
                    dcmd = f"drink {kw}"
                    commands_tried.append(dcmd)
                    try:
                        dres = await self.gate.send(dcmd, cooldown_key=f"survival:remote_drink:{kw}")
                        if dres.outcome == "ok":
                            satisfied.append("water")
                            out_meta["water_source"] = "remote_shop"
                            out_meta["water_item"] = dest["item_name"]
                        else:
                            failed[need] = dres.failure_reason or dres.outcome
                    except FailedActionError as exc:
                        failed[need] = str(exc)

            elif need == "food":
                if dest["kind"] == "hilorex":
                    h_res = await self.satisfy_hunger(
                        room_lines=["Avatar of Hilorex stands here."],
                        allow_remote_resupply=False,
                    )
                    commands_tried.extend(h_res.commands_tried)
                    if h_res.satisfied:
                        satisfied.append("food")
                        out_meta["food_source"] = "remote_hilorex"
                        out_meta["food_item"] = h_res.item_used
                    else:
                        failed[need] = h_res.reason or "hilorex_failed"
                else:
                    kw = dest["keyword"]
                    bcmd = f"buy {kw}"
                    commands_tried.append(bcmd)
                    try:
                        bres = await self.gate.send(bcmd, cooldown_key=f"survival:remote_buy_food:{kw}")
                    except FailedActionError as exc:
                        failed[need] = str(exc)
                        continue
                    if bres.outcome != "ok":
                        failed[need] = bres.failure_reason or bres.outcome
                        continue
                    self._debit_resupply_purchase(dest.get("price"), str(dest.get("currency") or "gold"))
                    ecmd = f"eat {kw}"
                    commands_tried.append(ecmd)
                    try:
                        eres = await self.gate.send(ecmd, cooldown_key=f"survival:remote_eat:{kw}")
                        if eres.outcome == "ok":
                            e_joined = "\n".join(strip_ansi(l) for l in eres.lines).lower()
                            if not any(h in e_joined for h in EAT_FULLNESS_HINTS):
                                self.learn_food_if_eaten(dest["item_name"], kw, source="remote_shop")
                            satisfied.append("food")
                            out_meta["food_source"] = "remote_shop_via_recall" if used_recall else "remote_shop"
                            out_meta["food_item"] = dest["item_name"]
                        else:
                            failed[need] = eres.failure_reason or eres.outcome
                    except FailedActionError as exc:
                        failed[need] = str(exc)

            elif need == "heal":
                kw = dest["keyword"]
                bcmd = f"buy {kw}"
                commands_tried.append(bcmd)
                try:
                    bres = await self.gate.send(bcmd, cooldown_key=f"survival:remote_buy_heal:{kw}")
                    if bres.outcome == "ok":
                        self._debit_resupply_purchase(dest.get("price"), str(dest.get("currency") or "gold"))
                        item_key = "scroll_wehesl" if "wehesl" in str(dest["item_name"]).lower() else f"shop_{kw}"
                        self.db.upsert_consumable(
                            item_key=item_key,
                            item_name=dest["item_name"],
                            keyword=kw,
                            item_type="scroll",
                            role="healing",
                            count_delta=1,
                            identified=True,
                            source_type="shop",
                            source_room_key=dest["room_key"],
                            price=dest.get("price"),
                            needs_verification=False,
                        )
                        satisfied.append("heal")
                        out_meta["heal_item"] = dest["item_name"]
                    else:
                        failed[need] = bres.failure_reason or bres.outcome
                except FailedActionError as exc:
                    failed[need] = str(exc)

            elif need == "light":
                kw = dest["keyword"]
                bcmd = f"buy {kw}"
                commands_tried.append(bcmd)
                try:
                    bres = await self.gate.send(bcmd, cooldown_key=f"survival:remote_buy_light:{kw}")
                except FailedActionError as exc:
                    failed[need] = str(exc)
                    continue
                if bres.outcome != "ok":
                    failed[need] = bres.failure_reason or bres.outcome
                    continue
                self._debit_resupply_purchase(dest.get("price"), str(dest.get("currency") or "gold"))
                hcmd = f"hold {kw}"
                commands_tried.append(hcmd)
                try:
                    hres = await self.gate.send(hcmd, cooldown_key=f"survival:remote_hold_light:{kw}")
                    if hres.outcome == "ok":
                        self.db.upsert_equipped_gear(
                            slot="light",
                            item_key=None,
                            item_name=dest["item_name"],
                            keyword=kw,
                            score=1.0,
                        )
                        self.db.set_kv("light_needed", False)
                        satisfied.append("light")
                        out_meta["light_item"] = dest["item_name"]
                    else:
                        failed[need] = hres.failure_reason or hres.outcome
                except FailedActionError as exc:
                    failed[need] = str(exc)

        resumed_origin = False
        if return_to_origin and origin_room:
            cur_end = self.db.get_character_state().get("room_key")
            if cur_end == origin_room:
                resumed_origin = True
            elif cur_end and (
                find_shortest_path(
                    self.db,
                    cur_end,
                    origin_room,
                    avoid_dangerous=True,
                    char_level=self._char_level_for_path(),
                    now_utc=self._now_utc(),
                )
                is not None
            ):
                resumed_origin, _ = await self._travel_to_room_safe(
                    origin_room,
                    mapper=eff_mapper,
                    commands_tried=commands_tried,
                )

        return {
            "satisfied": satisfied,
            "failed": failed,
            "commands_tried": commands_tried,
            "resumed_origin": resumed_origin,
            "origin_room_key": origin_room,
            **out_meta,
        }

    # ------------------------------------------------------------------
    # Blood points (bp) fatal-0 guard, early refill & method learning
    # ------------------------------------------------------------------
    def uses_blood_points(self) -> bool:
        st = self.db.get_character_state()
        if (st.get("resource_type") or "").lower() == "bp":
            return True
        cls = (st.get("class_name") or "").lower()
        race = (st.get("race") or "").lower()
        return cls in BP_CLASSES or race in BP_CLASSES

    def can_spend_bp(self, estimated_cost: int) -> tuple[bool, str]:
        """Rule 4: bp reaching 0 is FATAL for vampires and demons. Maintain buffer."""
        if not self.uses_blood_points():
            return True, "not_bp_user"
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        if bp_cur is None:
            return False, "bp_unknown"
        remaining = int(bp_cur) - int(estimated_cost)
        if remaining <= self.bp_safety_buffer:
            return (
                False,
                f"bp_buffer_guard:{bp_cur}-cost({estimated_cost})={remaining}<={self.bp_safety_buffer}",
            )
        return True, "ok"

    def is_bp_critical(self) -> bool:
        if not self.uses_blood_points():
            return False
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        return bp_cur is not None and int(bp_cur) <= self.bp_safety_buffer

    def needs_early_bp_refill(self, early_pct: float = 0.40) -> bool:
        """Return True early enough that Vampire/Demon never nears fatal 0 or even safety buffer."""
        if not self.uses_blood_points():
            return False
        st = self.db.get_character_state()
        bp_cur = st.get("resource_cur")
        bp_max = st.get("resource_max")
        if bp_cur is None:
            return False
        early_floor = self.bp_safety_buffer + 10
        if bp_max and int(bp_max) > 0:
            early_floor = max(early_floor, int(int(bp_max) * early_pct))
        return int(bp_cur) <= early_floor

    def learn_refill_methods_from_help(self, class_name: str, help_text: str) -> list[str]:
        """Extract confirmed bp/blood refill skill keywords from help text."""
        plain = strip_ansi(help_text)
        low = plain.lower()
        learned: list[str] = []
        if not any(tok in low for tok in ("blood", "bp", "restore", "drain", "absorb", "feed")):
            return learned

        # Only learn commands that actually appear in help text + match class skill or syntax
        for cand in ("absorb", "feed", "drain", "bloodlet", "siphon"):
            if re.search(rf"\b{cand}\b", low):
                self.db.upsert_class_refill_method(
                    class_name=class_name,
                    command=cand,
                    resource_type="bp",
                    source="help",
                )
                learned.append(cand)
        return learned

    def learn_refill_from_combat_line(
        self,
        class_name: Optional[str],
        plain_line: str,
        bp_delta: int = 0,
        action_used: Optional[str] = None,
    ) -> Optional[str]:
        """Learn class bp refill method directly from combat log + positive bp gain."""
        if not class_name:
            return None
        clean = strip_ansi(plain_line).strip()
        low = clean.lower()

        # Demon's `Your absorb ...` pattern from observed game logs
        if low.startswith("your absorb ") or (action_used and action_used.lower().startswith("absorb")):
            if bp_delta > 0 or low.startswith("your absorb "):
                self.db.upsert_class_refill_method(
                    class_name=class_name,
                    command="absorb",
                    resource_type="bp",
                    source="combat_log",
                    increment_success=(bp_delta > 0),
                )
                return "absorb"

        if bp_delta > 0 and action_used:
            cmd_word = action_used.strip().split()[0].lower()
            if cmd_word not in ("kill", "murder", "hit", "flee", "look", "stand", "wear", "get"):
                self.db.upsert_class_refill_method(
                    class_name=class_name,
                    command=cmd_word,
                    resource_type="bp",
                    source="combat_log",
                    increment_success=True,
                )
                return cmd_word
        return None

    def get_preferred_bp_refill_commands(self, class_name: Optional[str] = None) -> list[str]:
        st = self.db.get_character_state()
        cls = class_name or st.get("class_name")
        if not cls:
            return []
        learned = [r["command"] for r in self.db.get_class_refill_methods(cls)]
        # Also include verified refill skills present in `skills` table
        for cand in ("absorb", "feed", "drain", "bloodlet", "siphon"):
            if cand not in learned and self.db.character_has_skill(cls, cand):
                learned.append(cand)
        return learned

    async def refill_bp_early(
        self,
        target_mob: Optional[str] = None,
        *,
        class_name: Optional[str] = None,
    ) -> SurvivalResult:
        """Attempt early bp refill using class-learned / skill-verified methods through CommandGate."""
        commands_tried: list[str] = []
        methods = self.get_preferred_bp_refill_commands(class_name)
        for method in methods:
            cmd = f"{method} {target_mob}".strip() if target_mob else method
            cd_key = f"survival:bp_refill:{method}"
            if self.gate.is_on_cooldown(cd_key):
                continue
            commands_tried.append(cmd)
            try:
                res = await self.gate.send(cmd, cooldown_key=cd_key)
                if res.outcome == "ok":
                    return SurvivalResult(
                        satisfied=True,
                        source_used=f"bp_refill:{method}",
                        commands_tried=commands_tried,
                        item_used=method,
                    )
            except FailedActionError:
                continue
        return SurvivalResult(
            satisfied=False,
            source_used=None,
            commands_tried=commands_tried,
            reason="no_viable_bp_refill_method",
        )

    def check_alignment_in_range(self) -> tuple[bool, Optional[str]]:
        """Rule 3: Verify character alignment stays within required race/class limits."""
        st = self.db.get_character_state()
        align = st.get("alignment")
        if align is None:
            return True, None
        for scope_type, scope_name in (
            ("class", st.get("class_name")),
            ("race", st.get("race")),
        ):
            if not scope_name:
                continue
            row = self.db.conn.execute(
                """
                SELECT min_align, max_align FROM alignment_rules
                WHERE scope_type = ? AND LOWER(scope_name) = LOWER(?)
                """,
                (scope_type, scope_name),
            ).fetchone()
            if row:
                lo, hi = row["min_align"], row["max_align"]
                if lo is not None and int(align) < int(lo):
                    return False, f"{scope_type}:{scope_name} alignment {align} < min {lo}"
                if hi is not None and int(align) > int(hi):
                    return False, f"{scope_type}:{scope_name} alignment {align} > max {hi}"
        return True, None

    # ------------------------------------------------------------------
    # Death & timed 15-minute corpse recovery race
    # ------------------------------------------------------------------
    def start_corpse_timer(
        self,
        room_vnum: Optional[int] = None,
        room_key: Optional[str] = None,
    ) -> float:
        """Rule 5: Start 15-minute corpse decay deadline."""
        now_utc = self._now_utc()
        deadline_utc = now_utc + CORPSE_RECOVERY_SECONDS
        self.db.set_kv(
            "corpse_recovery",
            {
                "active": True,
                "death_utc": now_utc,
                "deadline_utc": deadline_utc,
                "room_vnum": room_vnum,
                "room_key": room_key,
            },
        )
        return deadline_utc

    def corpse_time_remaining(self) -> Optional[float]:
        info = self.db.get_kv("corpse_recovery")
        if not info or not isinstance(info, dict) or not info.get("active"):
            return None
        deadline_utc = _valid_utc_epoch(info.get("deadline_utc"))
        if deadline_utc is None:
            # Legacy monotonic-only record (e.g. deadline_clock) or corrupt/ambiguous entry:
            # never interpret monotonic clock across restarts or extend recovery deadline.
            return 0.0
        now_utc = self._now_utc()
        death_utc = _valid_utc_epoch(info.get("death_utc"))
        if death_utc is not None:
            deadline_utc = min(deadline_utc, death_utc + CORPSE_RECOVERY_SECONDS)
        rem = max(0.0, deadline_utc - now_utc)
        return min(rem, CORPSE_RECOVERY_SECONDS)

    def clear_corpse_timer(self) -> None:
        self.db.set_kv("corpse_recovery", {"active": False})

    async def ensure_corpse_recovery_helps(self) -> dict[str, Optional[str]]:
        """Rule 2: Read `help recall` and `help supplicate` first before using them."""
        helps: dict[str, Optional[str]] = {}
        for topic in ("recall", "supplicate"):
            body = self.db.get_help_topic_body(topic)
            if body is None and not self.gate.is_on_cooldown(f"survival:help:{topic}"):
                try:
                    res = await self.gate.send(
                        f"help {topic}", cooldown_key=f"survival:help:{topic}"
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

    @staticmethod
    def help_allows_recall_selection(help_recall_text: Optional[str]) -> bool:
        if not help_recall_text:
            return False
        low = help_recall_text.lower()
        return any(
            hint in low
            for hint in ("recall set", "recall <", "select", "choose", "multiple", "sanctuary", "city")
        )

    def select_nearest_recall_point(
        self,
        hunt_room_key: str,
        recall_points: dict[str, str],
        help_recall_text: Optional[str] = None,
    ) -> Optional[tuple[str, str, int]]:
        """Pick the verified recall point (tag, room_key, distance) closest to hunting zone."""
        if not recall_points:
            return None
        body = help_recall_text if help_recall_text is not None else self.db.get_help_topic_body("recall")
        if not self.help_allows_recall_selection(body):
            first_tag, first_room = next(iter(recall_points.items()))
            return (first_tag, first_room, 0)

        best: Optional[tuple[str, str, int]] = None
        char_lvl = self._char_level_for_path()
        now_utc = self._now_utc()
        for tag, r_key in recall_points.items():
            path = find_shortest_path(
                self.db,
                r_key,
                hunt_room_key,
                avoid_dangerous=True,
                char_level=char_lvl,
                now_utc=now_utc,
            )
            if path is None:
                continue
            dist = len(path)
            if best is None or dist < best[2]:
                best = (tag, r_key, dist)
        return best

    async def attempt_recall_escape(
        self,
        *,
        cooldown_key: str = "survival:recall",
        allow_plain_recall: bool = True,
    ) -> dict[str, Any]:
        """Try `recall`, unlocked `word of recall`, then a verified Nestor recall book (`role='recall'`)."""
        st = self.db.get_character_state()
        cls = st.get("class_name")
        lvl = int(st.get("level") or 1)
        failure_phrases = (
            "lost your concentration",
            "you failed",
            "you can't",
            "you cannot",
            "not enough",
            "haven't learned",
            "don't know",
            "no recall",
            "nothing happens",
            "huh?",
        )
        last_reason: Optional[str] = None

        if allow_plain_recall and not self.gate.is_on_cooldown(cooldown_key):
            try:
                rres = await self.gate.send("recall", cooldown_key=cooldown_key)
                joined = "\n".join(strip_ansi(l) for l in rres.lines).lower()
                if rres.outcome == "ok" and not any(p in joined for p in failure_phrases):
                    return {
                        "recalled": True,
                        "command": "recall",
                        "method": "recall",
                        "lines": rres.lines,
                        "reason": "ok",
                    }
                last_reason = rres.failure_reason or joined[:120] or "recall_failed"
            except FailedActionError as exc:
                last_reason = str(exc)

        if self.db.character_has_unlocked_skill(cls, "word of recall", lvl):
            wor_cd = f"{cooldown_key}:word_of_recall"
            bp_ok, bp_why = self.can_spend_bp(2)
            if bp_ok and not self.gate.is_on_cooldown(wor_cd):
                try:
                    wres = await self.gate.send("cast 'word of recall'", cooldown_key=wor_cd)
                    joined = "\n".join(strip_ansi(l) for l in wres.lines).lower()
                    if wres.outcome == "ok" and not any(p in joined for p in failure_phrases):
                        return {
                            "recalled": True,
                            "command": "cast 'word of recall'",
                            "method": "word_of_recall",
                            "lines": wres.lines,
                            "reason": "ok",
                        }
                    last_reason = wres.failure_reason or joined[:120] or "word_of_recall_failed"
                except FailedActionError as exc:
                    last_reason = str(exc)
            elif not bp_ok:
                last_reason = bp_why

        if (
            self.supplies is not None
            and hasattr(self.supplies, "has_verified_recall_book")
            and self.supplies.has_verified_recall_book() is not None
        ):
            book_res = await self.supplies.use_recall_book()
            if book_res.get("used"):
                return {
                    "recalled": True,
                    "command": book_res.get("command"),
                    "method": "recall_book",
                    "lines": book_res.get("lines") or [],
                    "dropped": bool(book_res.get("dropped")),
                    "reason": "recall_book",
                }
            last_reason = str(book_res.get("reason") or last_reason or "recall_book_failed")

        return {
            "recalled": False,
            "command": None,
            "method": None,
            "lines": [],
            "reason": last_reason or "no_recall_method_available",
        }

    @staticmethod
    def _supplicate_command_from_help(help_supplicate_text: Optional[str]) -> Optional[str]:
        if not help_supplicate_text:
            return None
        low = help_supplicate_text.lower()
        if "supplicate corpse" in low or "corpse" in low:
            return "supplicate corpse"
        if "supplicate" in low:
            return "supplicate"
        return None

    def is_corpse_unrecoverable(self, death_room_key: Optional[str]) -> tuple[bool, Optional[str]]:
        """Return (True, reason) when corpse is in/adjacent to Ankheg or entry-aggro hazard."""
        if not death_room_key:
            return False, None
        room = self.db.get_room(death_room_key)
        if room:
            mob_low = str(room.get("aggro_mob_name") or "").lower()
            reason_low = str(room.get("danger_reason") or "").lower()
            if room.get("aggro_on_entry") or "ankheg" in mob_low or "ankheg" in reason_low:
                return True, f"unrecoverable_hazard:{room.get('aggro_mob_name') or room.get('danger_reason') or death_room_key}"
        if self.db.is_yigos_room(death_room_key):
            return True, "unrecoverable_yigos_adjacent_to_ankheg"
        adj = self.db.is_room_adjacent_to_danger(death_room_key)
        if adj is not None:
            adj_mob = str(adj.get("aggro_mob_name") or "").lower()
            adj_why = str(adj.get("danger_reason") or "").lower()
            if adj.get("aggro_on_entry") or "ankheg" in adj_mob or "ankheg" in adj_why:
                return True, f"unrecoverable_adjacent_hazard:{adj.get('aggro_mob_name') or adj.get('danger_reason')}"
        return False, None

    def corpse_run_cost(
        self,
        death_room_key: str,
        recall_room_key: str,
        *,
        help_supplicate_text: Optional[str] = None,
    ) -> float:
        """Estimate corpse-run cost in seconds, or math.inf for unrecoverable hazards without supplication."""
        sup_text = (
            help_supplicate_text
            if help_supplicate_text is not None
            else self.db.get_help_topic_body("supplicate")
        )
        unrec, _ = self.is_corpse_unrecoverable(death_room_key)
        if unrec:
            if self._supplicate_command_from_help(sup_text) is None:
                return math.inf
            return 0.0
        if death_room_key == recall_room_key:
            return 0.0
        char_lvl = self._char_level_for_path()
        now_utc = self._now_utc()
        safe_path = find_shortest_path(
            self.db,
            recall_room_key,
            death_room_key,
            avoid_dangerous=True,
            char_level=char_lvl,
            now_utc=now_utc,
        )
        if safe_path is not None:
            return float(len(safe_path)) * 3.0
        unsafe_path = find_shortest_path(
            self.db,
            recall_room_key,
            death_room_key,
            avoid_dangerous=False,
            char_level=char_lvl,
            now_utc=now_utc,
        )
        if unsafe_path is not None:
            return float(len(unsafe_path)) * 3.0
        return math.inf

    async def recover_corpse(
        self,
        death_room_key: str,
        recall_room_key: str,
        *,
        mapper: Optional[Any] = None,
        recall_points: Optional[dict[str, str]] = None,
        short_time_threshold_sec: float = 180.0,
    ) -> dict[str, Any]:
        """Execute timed corpse recovery race via shortest verified path or deity supplication."""
        start_clock = self._clock()
        helps = await self.ensure_corpse_recovery_helps()
        remaining = self.corpse_time_remaining()
        st = self.db.get_character_state()
        death_room = self.db.get_room(death_room_key)
        death_vnum = death_room["vnum"] if death_room else st.get("room_vnum")

        if remaining is not None and remaining <= 0.0:
            self.db.record_corpse_recovery_log(
                death_room_vnum=death_vnum,
                death_room_key=death_room_key,
                recall_vnum=None,
                method="none",
                path_steps=0,
                elapsed_sec=0.0,
                outcome="expired",
                notes="Corpse timer already expired before recovery started.",
            )
            return {"outcome": "expired", "method": "none", "steps": 0}

        # Select nearest recall point if multiple are supported by `help recall`
        selected_recall_tag: Optional[str] = None
        chosen_recall_key = recall_room_key
        if recall_points:
            sel = self.select_nearest_recall_point(
                death_room_key, recall_points, helps.get("recall")
            )
            if sel:
                selected_recall_tag, chosen_recall_key, _ = sel

        recall_room = self.db.get_room(chosen_recall_key)
        recall_vnum = recall_room["vnum"] if recall_room else None

        char_lvl = self._char_level_for_path(st)
        now_utc = self._now_utc()
        safe_path = find_shortest_path(
            self.db,
            chosen_recall_key,
            death_room_key,
            avoid_dangerous=True,
            char_level=char_lvl,
            now_utc=now_utc,
        )
        unsafe_path = (
            safe_path
            if safe_path is not None
            else find_shortest_path(
                self.db,
                chosen_recall_key,
                death_room_key,
                avoid_dangerous=False,
                char_level=char_lvl,
                now_utc=now_utc,
            )
        )

        path_blocked_or_dangerous = safe_path is None
        time_is_short = remaining is not None and remaining < short_time_threshold_sec
        supplicate_cmd = self._supplicate_command_from_help(helps.get("supplicate"))
        unrec, unrec_reason = self.is_corpse_unrecoverable(death_room_key)

        # Use deity supplication when path is blocked, dangerous, unrecoverable, or time is short
        if (unrec or path_blocked_or_dangerous or time_is_short) and supplicate_cmd:
            try:
                sres = await self.gate.send(supplicate_cmd, cooldown_key="survival:supplicate")
                if sres.outcome == "ok":
                    await self.gate.send("get all corpse", cooldown_key="survival:get_corpse")
                    await self.gate.send("wear all", cooldown_key="survival:wear_all")
                    self.clear_corpse_timer()
                    elapsed = max(0.0, self._clock() - start_clock)
                    self.db.record_corpse_recovery_log(
                        death_room_vnum=death_vnum,
                        death_room_key=death_room_key,
                        recall_vnum=recall_vnum,
                        method="supplicate",
                        path_steps=0,
                        elapsed_sec=elapsed,
                        outcome="recovered",
                        notes=f"Used '{supplicate_cmd}' (unrec={unrec}, blocked={path_blocked_or_dangerous}, short_time={time_is_short})",
                    )
                    return {"outcome": "recovered", "method": "supplicate", "steps": 0, "command": supplicate_cmd}
            except FailedActionError:
                pass

        if unrec:
            elapsed = max(0.0, self._clock() - start_clock)
            self.db.record_corpse_recovery_log(
                death_room_vnum=death_vnum,
                death_room_key=death_room_key,
                recall_vnum=recall_vnum,
                method="none",
                path_steps=0,
                elapsed_sec=elapsed,
                outcome="unrecoverable",
                notes=f"Unrecoverable corpse hazard ({unrec_reason}) and supplication unavailable; skipping walk.",
            )
            return {
                "outcome": "unrecoverable",
                "method": "none",
                "steps": 0,
                "reason": unrec_reason,
            }

        # Otherwise walk shortest verified path from chosen recall point
        chosen_path = safe_path if safe_path is not None else unsafe_path
        if chosen_path is None:
            elapsed = max(0.0, self._clock() - start_clock)
            self.db.record_corpse_recovery_log(
                death_room_vnum=death_vnum,
                death_room_key=death_room_key,
                recall_vnum=recall_vnum,
                method="path",
                path_steps=0,
                elapsed_sec=elapsed,
                outcome="failed",
                notes="No verified path from recall point to death room and supplication unavailable.",
            )
            return {"outcome": "failed", "method": "path", "steps": 0, "reason": "no_path"}

        if selected_recall_tag and self.help_allows_recall_selection(helps.get("recall")):
            try:
                await self.gate.send(f"recall {selected_recall_tag}", cooldown_key="survival:recall_select")
            except FailedActionError:
                pass

        steps_done = 0
        for direction, dest_key in chosen_path:
            if mapper is not None:
                ok, _ = await mapper.step_move(direction, expected_to_key=dest_key)
                if not ok:
                    elapsed = max(0.0, self._clock() - start_clock)
                    self.db.record_corpse_recovery_log(
                        death_room_vnum=death_vnum,
                        death_room_key=death_room_key,
                        recall_vnum=recall_vnum,
                        method="path",
                        path_steps=steps_done,
                        elapsed_sec=elapsed,
                        outcome="failed",
                        notes=f"Step '{direction}' toward {dest_key} failed during corpse run.",
                    )
                    return {"outcome": "failed", "method": "path", "steps": steps_done}
            else:
                res = await self.gate.send(direction, cooldown_key=f"survival:corpse_move:{direction}:{steps_done}")
                if res.outcome != "ok":
                    elapsed = max(0.0, self._clock() - start_clock)
                    self.db.record_corpse_recovery_log(
                        death_room_vnum=death_vnum,
                        death_room_key=death_room_key,
                        recall_vnum=recall_vnum,
                        method="path",
                        path_steps=steps_done,
                        elapsed_sec=elapsed,
                        outcome="failed",
                        notes=f"Move '{direction}' failed: {res.failure_reason}",
                    )
                    return {"outcome": "failed", "method": "path", "steps": steps_done}
            steps_done += 1

        try:
            loot_res = await self.gate.send("get all corpse", cooldown_key="survival:get_corpse")
            await self.gate.send("wear all", cooldown_key="survival:wear_all")
            recovered_ok = loot_res.outcome == "ok"
        except FailedActionError:
            recovered_ok = False

        elapsed = max(0.0, self._clock() - start_clock)
        outcome = "recovered" if recovered_ok else "failed"
        if recovered_ok:
            self.clear_corpse_timer()
        self.db.record_corpse_recovery_log(
            death_room_vnum=death_vnum,
            death_room_key=death_room_key,
            recall_vnum=recall_vnum,
            method="path",
            path_steps=steps_done,
            elapsed_sec=elapsed,
            outcome=outcome,
            notes=f"Walked {steps_done} verified steps from {chosen_recall_key}",
        )
        return {"outcome": outcome, "method": "path", "steps": steps_done, "recall_room_key": chosen_recall_key}

    # ------------------------------------------------------------------
    # Efficiency Part 1: Partial Rest Policy & Regeneration Rooms
    # ------------------------------------------------------------------
    def learn_regen_rooms_from_help(self) -> list[dict[str, Any]]:
        """Extract regeneration rooms from help topics (e.g. `help start`: Magical Room sw of Hilorex)."""
        topics = self.db.get_all_help_topics_with_body()
        learned: list[dict[str, Any]] = []
        seen_titles: set[str] = set()

        room_phrase_re = re.compile(
            r"\b(?:[Tt]he\s+|[Aa]n?\s+)?([A-Z][A-Za-z0-9' -]{1,36}\s+(?:Room|Chamber|Sanctuary|Shrine|Altar|Spring|Grove|Hall|Fountain))\b(?:\s+((?:north|south|east|west|northeast|northwest|southeast|southwest|up|down)(?:east|west)?\s+of\s+[A-Z][A-Za-z0-9' -]{2,30}))?",
        )

        for t in topics:
            body = t.get("body_plain") or ""
            if not body:
                continue
            for raw_line in body.splitlines():
                line = strip_ansi(raw_line).strip()
                low = line.lower()
                if not any(k in low for k in ("regenerat", "regen", "mana much faster", "heal faster", "recover faster")):
                    continue
                res_type = "all"
                has_mana = any(k in low for k in ("mana", "psi", "spell"))
                has_hp = any(k in low for k in ("hp", "hitpoint", "health", "wound"))
                if has_mana and not has_hp:
                    res_type = "mana"
                elif has_hp and not has_mana:
                    res_type = "hp"

                mult = 2.0 if any(w in low for w in ("much faster", "rapidly", "double", "2x")) else 1.5
                matches = list(room_phrase_re.finditer(line))
                for m in matches:
                    title = m.group(1).strip()
                    location_hint = (m.group(2) or "").strip()
                    if title.lower() in seen_titles:
                        continue
                    seen_titles.add(title.lower())

                    # Match existing mapped room by title if already visited
                    db_room = self.db.conn.execute(
                        "SELECT room_key, area, title FROM rooms WHERE LOWER(title) = LOWER(?) LIMIT 1",
                        (title,),
                    ).fetchone()
                    if db_room:
                        r_key = db_room["room_key"]
                        r_area = db_room["area"]
                    else:
                        slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
                        r_key = f"help::{slug}"
                        r_area = location_hint or None

                    self.db.upsert_regen_room(
                        room_key=r_key,
                        area=r_area,
                        room_title=title,
                        resource_type=res_type,
                        regen_multiplier=mult,
                        source="help",
                        notes=f"From help {t['primary_keyword']}: {line}",
                    )
                    learned.append(
                        {
                            "room_key": r_key,
                            "room_title": title,
                            "area": r_area,
                            "resource_type": res_type,
                            "regen_multiplier": mult,
                            "location_hint": location_hint,
                        }
                    )
        return learned

    def record_regen_tick(
        self,
        room_key: Optional[str],
        *,
        hp_gain: int = 0,
        resource_gain: int = 0,
        elapsed_sec: float = 1.0,
        resource_type: str = "mana",
        area: Optional[str] = None,
        room_title: Optional[str] = None,
    ) -> Optional[dict[str, float]]:
        """Track observed regeneration rate in a room and promote fast regen rooms."""
        if not room_key or elapsed_sec <= 0.0:
            return None
        hp_rate = max(0.0, float(hp_gain) / float(elapsed_sec))
        res_rate = max(0.0, float(resource_gain) / float(elapsed_sec))
        if hp_rate <= 0.0 and res_rate <= 0.0:
            return None

        # Standard tick baseline ~ 1.0-2.0/sec when resting; promote noticeably faster rooms
        best_rate = max(hp_rate, res_rate)
        if best_rate >= 2.5:
            mult = round(min(4.0, max(1.25, best_rate / 2.0)), 2)
            r_type = "all" if (hp_rate >= 2.5 and res_rate >= 2.5) else (
                "hp" if hp_rate > res_rate else resource_type
            )
            self.db.upsert_regen_room(
                room_key=room_key,
                area=area,
                room_title=room_title,
                resource_type=r_type,
                regen_multiplier=mult,
                observed_hp_rate=round(hp_rate, 3),
                observed_res_rate=round(res_rate, 3),
                source="observed",
                notes=f"Observed regen hp/s={hp_rate:.2f}, res/s={res_rate:.2f}",
            )
        return {"hp_rate": hp_rate, "res_rate": res_rate}

    def find_best_regen_room(
        self,
        current_room_key: Optional[str] = None,
        *,
        resource_type: Optional[str] = None,
        max_steps: int = 12,
    ) -> Optional[dict[str, Any]]:
        """Find best reachable regen room (preferring visited DB rooms with verified paths)."""
        rooms = self.db.get_regen_rooms(resource_type=resource_type)
        if not rooms:
            return None

        cur_key = current_room_key or self.db.get_character_state().get("room_key")
        best_choice: Optional[dict[str, Any]] = None
        best_score = -1e9

        for rr in rooms:
            r_key = rr["room_key"]
            # Link help:: placeholder if real room was visited later
            if r_key.startswith("help::") and rr.get("room_title"):
                matched = self.db.conn.execute(
                    "SELECT room_key, area, title FROM rooms WHERE LOWER(title) = LOWER(?) LIMIT 1",
                    (rr["room_title"],),
                ).fetchone()
                if matched:
                    r_key = matched["room_key"]
                    self.db.upsert_regen_room(
                        room_key=r_key,
                        area=matched["area"],
                        room_title=matched["title"],
                        resource_type=rr["resource_type"],
                        regen_multiplier=float(rr["regen_multiplier"]),
                        observed_hp_rate=float(rr.get("observed_hp_rate") or 0.0),
                        observed_res_rate=float(rr.get("observed_res_rate") or 0.0),
                        source=rr.get("source") or "help",
                        notes=rr.get("notes"),
                    )
                else:
                    continue

            if cur_key and r_key == cur_key:
                dist = 0
                path: list[tuple[str, str]] = []
            elif cur_key:
                found = find_shortest_path(
                    self.db,
                    cur_key,
                    r_key,
                    avoid_dangerous=True,
                    char_level=self._char_level_for_path(),
                    now_utc=self._now_utc(),
                )
                if found is None or len(found) > max_steps:
                    continue
                path = found
                dist = len(found)
            else:
                continue

            score = float(rr["regen_multiplier"]) * 10.0 + float(rr.get("observed_res_rate") or 0.0) - (dist * 1.25)
            if score > best_score:
                best_score = score
                best_choice = {
                    **rr,
                    "room_key": r_key,
                    "path": path,
                    "steps": dist,
                    "score": round(score, 2),
                }
        return best_choice

    def compute_rest_threshold(self, target_mob: Optional[str] = None) -> dict[str, Any]:
        """Compute minimum HP and resource needed for the next fight (never rest needlessly to 100%)."""
        st = self.db.get_character_state()
        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        res_cur = st.get("resource_cur")
        res_max = st.get("resource_max")
        res_type = (st.get("resource_type") or "mana").lower()

        if hp_cur is None or not hp_max or int(hp_max) <= 0:
            return {
                "needs_rest": False,
                "target_hp": 0,
                "target_res": 0,
                "hp_cur": int(hp_cur or 0),
                "hp_max": int(hp_max or 0),
                "res_cur": int(res_cur or 0),
                "res_max": int(res_max or 0),
                "reason": "vitals_unknown",
            }

        hp_cur_i = int(hp_cur)
        hp_max_i = int(hp_max)
        res_cur_i = int(res_cur or 0)
        res_max_i = int(res_max or 0)

        # Estimate damage & resource cost from clean/legacy mob_encounters first, falling back to combat_logs
        dmg_samples: list[float] = []
        res_samples: list[float] = []
        has_encounter_dmgs = False

        if target_mob:
            enc_rows = [
                r
                for r in self.db.get_mob_encounters(target_mob.strip(), limit=25)
                if str(r.get("outcome") or "").strip().lower() == "victory"
            ]
            if enc_rows:
                has_encounter_dmgs = True
                clean_dmgs: list[float] = []
                legacy_dmgs: list[float] = []
                confounded_cnt = 0
                for r in enc_rows:
                    mc = r.get("measurement_confidence")
                    if mc is not None and str(mc).strip() != "":
                        mc_str = str(mc).strip().lower()
                        if mc_str in ("clean", "partial") and r.get("clean_damage_taken") is not None:
                            clean_dmgs.append(float(r["clean_damage_taken"]))
                        elif mc_str in ("confounded", "unmeasured"):
                            confounded_cnt += 1
                    elif r.get("damage_taken") is not None:
                        legacy_dmgs.append(float(r["damage_taken"]))
                if clean_dmgs:
                    dmg_samples = clean_dmgs[:10]
                elif legacy_dmgs and confounded_cnt == 0:
                    dmg_samples = legacy_dmgs[:10]

            clog_rows = self.db.conn.execute(
                """
                SELECT damage_taken, resource_used FROM combat_logs
                WHERE LOWER(mob_name) = LOWER(?) AND result = 'victory'
                ORDER BY id DESC LIMIT 10
                """,
                (target_mob.strip(),),
            ).fetchall()
            if clog_rows:
                res_samples = [float(r["resource_used"] or 0) for r in clog_rows]
                if not has_encounter_dmgs and not dmg_samples:
                    dmg_samples = [float(r["damage_taken"] or 0) for r in clog_rows]
        if not has_encounter_dmgs and not dmg_samples and not res_samples:
            area = st.get("room_area")
            if area:
                area_enc = self.db.conn.execute(
                    """
                    SELECT * FROM mob_encounters
                    WHERE LOWER(area) = LOWER(?) AND LOWER(outcome) = 'victory'
                    ORDER BY utc_epoch DESC, id DESC LIMIT 25
                    """,
                    (area,),
                ).fetchall()
                if area_enc:
                    has_encounter_dmgs = True
                    clean_dmgs = []
                    legacy_dmgs = []
                    confounded_cnt = 0
                    for row_a in area_enc:
                        r = dict(row_a)
                        mc = r.get("measurement_confidence")
                        if mc is not None and str(mc).strip() != "":
                            mc_str = str(mc).strip().lower()
                            if mc_str in ("clean", "partial") and r.get("clean_damage_taken") is not None:
                                clean_dmgs.append(float(r["clean_damage_taken"]))
                            elif mc_str in ("confounded", "unmeasured"):
                                confounded_cnt += 1
                        elif r.get("damage_taken") is not None:
                            legacy_dmgs.append(float(r["damage_taken"]))
                    if clean_dmgs:
                        dmg_samples = clean_dmgs[:15]
                    elif legacy_dmgs and confounded_cnt == 0:
                        dmg_samples = legacy_dmgs[:15]

                clog_rows = self.db.conn.execute(
                    """
                    SELECT damage_taken, resource_used FROM combat_logs
                    WHERE LOWER(area) = LOWER(?) AND result = 'victory'
                    ORDER BY id DESC LIMIT 15
                    """,
                    (area,),
                ).fetchall()
                if clog_rows:
                    res_samples = [float(r["resource_used"] or 0) for r in clog_rows]
                    if not has_encounter_dmgs and not dmg_samples:
                        dmg_samples = [float(r["damage_taken"] or 0) for r in clog_rows]

        ad = self.db.get_merged_adaptive_params(
            mob_name=target_mob,
            area=st.get("room_area"),
            class_name=st.get("class_name"),
        )
        rest_hp_mult = max(1.0, float(ad.get("rest_hp_mult") or 1.4))

        if dmg_samples:
            avg_dmg = sum(dmg_samples) / len(dmg_samples)
            max_dmg = max(dmg_samples)
            avg_res = (sum(res_samples) / len(res_samples)) if res_samples else 0.0
            hp_need = int(max(avg_dmg * rest_hp_mult, max_dmg * 1.15, hp_max_i * 0.40))
            res_need = int(max(avg_res * 1.25, res_max_i * 0.25)) if res_max_i > 0 else 0
        else:
            hp_need = int(hp_max_i * 0.55)
            avg_res = (sum(res_samples) / len(res_samples)) if res_samples else 0.0
            res_need = (
                int(max(avg_res * 1.25, res_max_i * 0.25))
                if (res_samples and res_max_i > 0)
                else (int(res_max_i * 0.35) if res_max_i > 0 else 0)
            )

        # Incorporate corroborated empirical encounter burst guidance upward only
        if self.knowledge is not None and target_mob:
            try:
                g = self.knowledge.get_effective_guidance(
                    target_mob,
                    domain="combat_encounter",
                    class_name=st.get("class_name"),
                    level=st.get("level"),
                )
                best_cl = g.get("best_claim")
                if best_cl and best_cl.get("source_type") == "empirical":
                    mbp = (best_cl.get("effects") or {}).get("max_burst_pct")
                    if mbp is not None and float(mbp) > 0:
                        hp_need = max(hp_need, int(hp_max_i * min(0.95, float(mbp) * 1.25)))
            except Exception:
                pass

        # Clamp strictly below/up to max; for bp users keep safety buffer + margin
        target_hp = min(hp_max_i, max(1, hp_need))
        if self.uses_blood_points():
            target_res = min(res_max_i, max(res_need, self.bp_safety_buffer + 10)) if res_max_i > 0 else 0
        elif res_type in ("m", "mana", "psi"):
            target_res = min(res_max_i, res_need) if res_max_i > 0 else 0
        else:
            target_res = 0

        low_hp = hp_cur_i < hp_max_i and hp_cur_i < target_hp
        low_res = res_max_i > 0 and res_cur_i < res_max_i and res_cur_i < target_res
        needs_rest = bool(low_hp or low_res)
        reason = "ready"
        if low_hp and low_res:
            reason = f"hp({hp_cur_i}/{target_hp})_and_res({res_cur_i}/{target_res})"
        elif low_hp:
            reason = f"hp({hp_cur_i}<{target_hp})"
        elif low_res:
            reason = f"res({res_cur_i}<{target_res})"

        return {
            "needs_rest": needs_rest,
            "target_hp": target_hp,
            "target_res": target_res,
            "hp_cur": hp_cur_i,
            "hp_max": hp_max_i,
            "res_cur": res_cur_i,
            "res_max": res_max_i,
            "reason": reason,
        }

    async def cast_best_out_of_combat_heal(
        self,
        target_hp: Optional[int] = None,
        *,
        max_casts: int = 3,
    ) -> dict[str, Any]:
        """Cast strongest unlocked heal spell out of combat for non-bp classes via CommandGate."""
        if self.uses_blood_points():
            return {"healed": False, "casts": 0, "commands": [], "reason": "uses_blood_points"}

        st = self.db.get_character_state()
        if st.get("in_combat"):
            return {"healed": False, "casts": 0, "commands": [], "reason": "in_combat"}

        hp_cur = st.get("hp_cur")
        hp_max = st.get("hp_max")
        if hp_cur is None or not hp_max or int(hp_max) <= 0:
            return {"healed": False, "casts": 0, "commands": [], "reason": "vitals_unknown"}

        hp_before = int(hp_cur)
        hp_max_i = int(hp_max)
        goal_hp = min(hp_max_i, int(target_hp)) if target_hp is not None else hp_max_i
        if hp_before >= goal_hp:
            return {"healed": False, "casts": 0, "commands": [], "reason": "already_at_target"}

        cls = st.get("class_name")
        if not cls:
            return {"healed": False, "casts": 0, "commands": [], "reason": "class_unknown"}

        ooc_spells: tuple[tuple[str, int], ...] = (
            ("restoration", 50),
            ("heal", 35),
            ("cure critical", 20),
            ("cure serious", 15),
            ("cure light", 10),
        )
        parser = StreamParser()
        commands: list[str] = []
        failed_spells: set[str] = set()
        casts = 0

        for _ in range(max(1, int(max_casts))):
            cur_st = self.db.get_character_state()
            if cur_st.get("in_combat"):
                break
            cur_hp = int(cur_st.get("hp_cur") or 0)
            if cur_hp >= goal_hp:
                break

            cur_lvl = int(cur_st.get("level") or 1)
            res_cur = cur_st.get("resource_cur")
            chosen: Optional[tuple[str, int]] = None
            for sp_name, est_cost in ooc_spells:
                if sp_name in failed_spells:
                    continue
                if not self.db.character_has_unlocked_skill(cls, sp_name, cur_lvl):
                    continue
                if res_cur is not None and int(res_cur) < est_cost:
                    continue
                if self.gate.is_on_cooldown(f"survival:ooc_heal:{sp_name}"):
                    continue
                chosen = (sp_name, est_cost)
                break

            if chosen is None:
                break

            sp_name, _ = chosen
            cmd = f"cast '{sp_name}'"
            try:
                res = await self.gate.send(
                    cmd,
                    cooldown_key=f"survival:ooc_heal:{sp_name}",
                    respect_cooldown=False,
                )
            except FailedActionError:
                failed_spells.add(sp_name)
                break

            joined_low = "\n".join(strip_ansi(l) for l in res.lines).lower()
            for raw_l in res.lines:
                clean_l = strip_ansi(raw_l).strip()
                pevt = parser.try_parse_prompt(clean_l, raw_l)
                if pevt is not None:
                    d = pevt.data
                    upd: dict[str, Any] = {"hp_cur": d["hp_cur"], "in_combat": 1 if d["in_combat"] else 0}
                    if "hp_max" in d:
                        upd["hp_max"] = d["hp_max"]
                    if "resource_cur" in d:
                        upd["resource_cur"] = d["resource_cur"]
                    if "resource_max" in d:
                        upd["resource_max"] = d["resource_max"]
                    self.db.update_character_vitals(**upd)

            refusal_tokens = (
                "don't have enough mana",
                "not enough mana",
                "you don't know",
                "haven't learned",
                "you can't",
                "you cannot",
                "lost your concentration",
            )
            if res.outcome != "ok" or any(tok in joined_low for tok in refusal_tokens):
                failed_spells.add(sp_name)
                continue

            casts += 1
            commands.append(cmd)
            if self.run_analyzer is not None and hasattr(self.run_analyzer, "record_heal_cast"):
                self.run_analyzer.record_heal_cast()

        hp_after = int(self.db.get_character_state().get("hp_cur") or hp_before)
        return {
            "healed": casts > 0,
            "casts": casts,
            "commands": commands,
            "hp_before": hp_before,
            "hp_after": hp_after,
            "reason": "healed" if casts > 0 else "no_heal_cast",
        }

    async def rest_for_next_fight(
        self,
        target_mob: Optional[str] = None,
        *,
        mapper: Optional[Any] = None,
        crawler: Optional[Any] = None,
        max_crawler_items: int = 3,
    ) -> dict[str, Any]:
        """Rest only until HP/resource meet next-fight threshold; travel to regen room and crawl help while resting."""
        self.learn_regen_rooms_from_help()
        st_check = self.db.get_character_state()
        if st_check.get("hp_max") is None or int(st_check.get("hp_max") or 0) <= 0:
            return {
                "rested": False,
                "needs_rest": False,
                "needs_prompt_max_hp": True,
                "reason": "hp_max_unknown",
            }
        plan = self.compute_rest_threshold(target_mob=target_mob)
        if not plan["needs_rest"]:
            return {"rested": False, "reason": "ready_for_next_fight", **plan}

        ooc_res = await self.cast_best_out_of_combat_heal(target_hp=plan["target_hp"])
        if ooc_res.get("healed"):
            plan = self.compute_rest_threshold(target_mob=target_mob)
            if not plan["needs_rest"]:
                return {
                    "rested": False,
                    "ooc_healed": True,
                    "ooc_heal": ooc_res,
                    "commands": list(ooc_res.get("commands") or []),
                    "ready_for_next_fight": True,
                    "reason": "ooc_heal_satisfied",
                    **plan,
                }

        st = self.db.get_character_state()
        start_ts = self._clock()
        moved_to_regen: Optional[str] = None
        best_regen = self.find_best_regen_room(
            st.get("room_key"),
            resource_type=(st.get("resource_type") or "mana"),
        )
        if best_regen and best_regen.get("steps", 0) > 0 and mapper is not None:
            for direction, next_key in best_regen["path"]:
                ok_m, _ = await mapper.step_move(direction, expected_to_key=next_key)
                if not ok_m:
                    break
                moved_to_regen = next_key

        commands_sent: list[str] = []
        if not self.gate.is_on_cooldown("survival:rest"):
            try:
                await self.gate.send("rest", cooldown_key="survival:rest")
                commands_sent.append("rest")
            except FailedActionError:
                pass

        # Advance background help crawl ONLY if >=10 kills, full HP, and not in combat
        crawl_res = None
        if crawler is not None and hasattr(crawler, "crawl_remaining_step"):
            try:
                st_crawl = self.db.get_character_state()
                hp_c = st_crawl.get("hp_cur")
                hp_m = st_crawl.get("hp_max")
                k_row = self.db.conn.execute("SELECT COUNT(*) AS c FROM kill_history").fetchone()
                kill_cnt = int(k_row["c"]) if k_row else 0
                if (
                    kill_cnt >= 10
                    and not st_crawl.get("in_combat")
                    and hp_c is not None
                    and hp_m is not None
                    and int(hp_m) > 0
                    and int(hp_c) >= int(hp_m)
                    and crawler.has_pending_background_crawl()
                ):
                    crawl_res = await crawler.crawl_remaining_step(max_items=max_crawler_items)
            except Exception:
                crawl_res = None

        # Check updated vitals after rest / crawl ticks
        after = self.compute_rest_threshold(target_mob=target_mob)
        hp_gain = max(0, after["hp_cur"] - plan["hp_cur"])
        res_gain = max(0, after["res_cur"] - plan["res_cur"])
        elapsed = max(0.1, self._clock() - start_ts)

        cur_after_state = self.db.get_character_state()
        if hp_gain > 0 or res_gain > 0:
            self.record_regen_tick(
                cur_after_state.get("room_key"),
                hp_gain=hp_gain,
                resource_gain=res_gain,
                elapsed_sec=elapsed,
                resource_type=(cur_after_state.get("resource_type") or "mana"),
                area=cur_after_state.get("room_area"),
                room_title=cur_after_state.get("room_title"),
            )

        if not after["needs_rest"] and commands_sent:
            try:
                await self.gate.send("stand", cooldown_key="survival:stand")
                commands_sent.append("stand")
            except FailedActionError:
                pass

        self.db.record_perf_metric(
            "rest",
            elapsed,
            area=cur_after_state.get("room_area"),
            target=target_mob,
            command="rest",
            detail={
                "target_hp": plan["target_hp"],
                "target_res": plan["target_res"],
                "regen_room": moved_to_regen or (best_regen["room_key"] if best_regen else None),
                "ready_after": not after["needs_rest"],
            },
        )
        return {
            "rested": True,
            "commands": commands_sent,
            "regen_room": moved_to_regen or (best_regen["room_key"] if best_regen else None),
            "ready_for_next_fight": not after["needs_rest"],
            "crawl_progress": crawl_res,
            **after,
        }

