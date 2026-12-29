"""Integrated Raw Telnet Capture, Replay & Closed-Loop Simulation System.

Runs 100% offline inside the existing `dod_bot_pkg` codebase using real production
parsing (`TelnetLineClient`, `StreamParser`), state updates (`BotBrain`, `BotDatabase`),
decision modules (`TaskPlanner`, `BotOrchestrator`, `CombatEngine`, `SurvivalPlanner`,
`WorldMapper`, `EquipmentManager`, `SkillsManager`, `QuestManager`, `SuppliesManager`),
and `CommandGate` safety checks—while strictly isolating outbound transport to an
in-memory `SimulatedMudWorld` and forbidding live MUD socket transmission.

PROVENANCE RULE:
All simulation and replay results carry `provenance='simulated'` or `'replay'` and
NEVER overwrite production knowledge or masquerade as `live_mud` or `empirical` truth.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import random
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.config import BotConfig, redact_secrets, scrub_log_text
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.parser import (
    SMAUG_DAMAGE_SEVERITY,
    looks_like_prompt,
    strip_ansi,
)
from dod_bot_pkg.telnet_client import TelnetLineClient

SIMULATION_PROVENANCE_VALUES = frozenset({"captured_raw", "replay", "simulated"})

_REVERSE_DIRS: dict[str, str] = {
    "north": "south",
    "south": "north",
    "east": "west",
    "west": "east",
    "up": "down",
    "down": "up",
    "northeast": "southwest",
    "southwest": "northeast",
    "northwest": "southeast",
    "southeast": "northwest",
}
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


class SimulationIsolationError(RuntimeError):
    """Raised if simulation isolation boundaries or live-MUD guards are violated."""


class FakeClock:
    """Deterministic virtual clock shared across Brain, Gate, Orchestrator & World."""

    def __init__(self, start_ts: float = 1_750_000_000.0) -> None:
        self._now = float(start_ts)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += max(0.0, float(seconds))
        return self._now

    def set(self, ts: float) -> float:
        self._now = float(ts)
        return self._now


def assert_simulation_sandbox_isolated(brain: BotBrain) -> None:
    """Verify hard boundary: no live Mudlet/Telnet sockets can ever transmit."""
    if not getattr(brain, "_simulation_isolated", False):
        raise SimulationIsolationError("BotBrain must be constructed with simulation_isolated=True")
    if getattr(brain, "writer", None) is not None:
        raise SimulationIsolationError("Live LuaSocket writer must be None in simulation")
    if getattr(brain, "_http_session_active", False):
        raise SimulationIsolationError("Live HTTP bridge session must be inactive in simulation")
    if str(getattr(brain, "_bridge_host", "")) != "simulation":
        raise SimulationIsolationError("Simulation bridge host must be locked to 'simulation'")
    if int(getattr(brain, "_bridge_port", -1)) != 0:
        raise SimulationIsolationError("Simulation bridge port must be 0")


def _compact_state_snapshot(db: BotDatabase) -> dict[str, Any]:
    st = db.get_character_state()
    return {
        "char_name": st.get("char_name"),
        "class_name": st.get("class_name"),
        "race": st.get("race"),
        "level": st.get("level"),
        "hp_cur": st.get("hp_cur"),
        "hp_max": st.get("hp_max"),
        "resource_type": st.get("resource_type"),
        "resource_cur": st.get("resource_cur"),
        "resource_max": st.get("resource_max"),
        "mv_cur": st.get("mv_cur"),
        "mv_max": st.get("mv_max"),
        "xp_cur": st.get("xp_cur"),
        "xp_needed": st.get("xp_needed"),
        "total_copper": st.get("total_copper"),
        "gold": st.get("gold"),
        "practice_points": st.get("practice_points"),
        "train_points": st.get("train_points"),
        "position": st.get("position"),
        "in_combat": bool(st.get("in_combat")),
        "room_vnum": st.get("room_vnum"),
        "room_title": st.get("room_title"),
        "room_area": st.get("room_area"),
        "room_key": st.get("room_key"),
        "opponent_condition": st.get("opponent_condition"),
        "mental_state": st.get("mental_state"),
        "alignment": st.get("alignment"),
        "corpse_recovery": db.get_kv("corpse_recovery"),
        "light_needed": bool(db.get_kv("light_needed")),
    }


def _compact_room_snapshot(db: BotDatabase, room_key: Optional[str]) -> Optional[dict[str, Any]]:
    if not room_key:
        return None
    r = db.get_room(str(room_key))
    if not r:
        return None
    exits = db.get_room_exits(str(room_key))
    return {
        "room_key": r.get("room_key"),
        "vnum": r.get("vnum"),
        "title": r.get("title"),
        "area": r.get("area"),
        "exits": [
            {
                "direction": ex.get("direction"),
                "to_room_key": ex.get("to_room_key"),
                "blocked_reason": ex.get("blocked_reason"),
                "is_locked": bool(ex.get("is_locked")),
                "is_closed": bool(ex.get("is_closed")),
            }
            for ex in exits
        ],
        "mobs_seen": db._json_load_obj(r.get("mobs_seen_json"), []),
        "items_seen": db._json_load_obj(r.get("items_seen_json"), []),
    }


# ----------------------------------------------------------------------
# 1. Raw Telnet / Stream Capture Recorder
# ----------------------------------------------------------------------
class TelnetCaptureRecorder:
    """Captures raw incoming Telnet/MUD streams, timestamps & before/after snapshots."""

    def __init__(
        self,
        db: BotDatabase,
        *,
        capture_id: Optional[str] = None,
        label: str = "raw_telnet_capture",
        source: str = "live_stream",
        provenance: str = "captured_raw",
        seed: Optional[int] = None,
        timing_mode: str = "realtime",
        clock: Optional[Callable[[], float]] = None,
        extra_secrets: Optional[list[str]] = None,
    ) -> None:
        if provenance not in SIMULATION_PROVENANCE_VALUES:
            raise ValueError(f"Invalid capture provenance {provenance!r}")
        self.db = db
        self.capture_id = capture_id or f"cap_{uuid.uuid4().hex[:10]}"
        self.label = label
        self.source = source
        self.provenance = provenance
        self.seed = seed
        self.timing_mode = timing_mode
        self._clock = clock or (lambda: 0.0)
        self._extra_secrets = list(extra_secrets or [])
        self._start_ts = float(self._clock())
        self._seq = 0
        self._active = False

    def start(self, *, metadata: Optional[dict[str, Any]] = None) -> str:
        init_state = _compact_state_snapshot(self.db)
        init_room = _compact_room_snapshot(self.db, init_state.get("room_key"))
        self._start_ts = float(self._clock())
        self.db.create_telnet_capture_session(
            self.capture_id,
            label=self.label,
            source=self.source,
            provenance=self.provenance,
            seed=self.seed,
            timing_mode=self.timing_mode,
            initial_state=init_state,
            initial_room=init_room or {},
            metadata=metadata or {},
        )
        self._active = True
        return self.capture_id

    @staticmethod
    def snapshot_state(db: BotDatabase) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
        st = _compact_state_snapshot(db)
        rm = _compact_room_snapshot(db, st.get("room_key"))
        return st, rm

    def _scrub(self, text: str) -> str:
        cleaned = redact_secrets(str(text or ""), self._extra_secrets)
        return scrub_log_text(cleaned, extra_secrets=self._extra_secrets)

    def record_raw_bytes_chunk(self, raw_bytes: bytes, *, direction: str = "raw_bytes_chunk") -> None:
        if not self._active:
            self.start()
        self._seq += 1
        rel_ts = max(0.0, float(self._clock()) - self._start_ts)
        # Never persist raw plaintext secrets if chunk contains credential strings
        decoded = raw_bytes.decode("utf-8", errors="replace")
        scrubbed = self._scrub(decoded)
        b64_val = (
            base64.b64encode(scrubbed.encode("utf-8")).decode("ascii")
            if scrubbed != decoded
            else base64.b64encode(raw_bytes).decode("ascii")
        )
        self.db.append_telnet_capture_event(
            self.capture_id,
            seq=self._seq,
            rel_ts_sec=rel_ts,
            direction=direction,
            raw_ansi=scrubbed,
            plain_text=strip_ansi(scrubbed),
            raw_b64=b64_val,
            is_prompt_hint=False,
            parsed_kind="raw_bytes_chunk",
        )

    def record_line_event(
        self,
        *,
        db: BotDatabase,
        raw_ansi: str,
        plain_text: str,
        is_prompt_hint: bool,
        parsed_kind: Optional[str],
        pre_state: Optional[dict[str, Any]],
        pre_room: Optional[dict[str, Any]],
    ) -> None:
        if not self._active:
            self.start()
        self._seq += 1
        rel_ts = max(0.0, float(self._clock()) - self._start_ts)
        post_state, post_room = self.snapshot_state(db)
        self.db.append_telnet_capture_event(
            self.capture_id,
            seq=self._seq,
            rel_ts_sec=rel_ts,
            direction="inbound",
            raw_ansi=self._scrub(raw_ansi),
            plain_text=self._scrub(plain_text),
            is_prompt_hint=is_prompt_hint,
            parsed_kind=parsed_kind,
            pre_state=pre_state,
            post_state=post_state,
            pre_room=pre_room,
            post_room=post_room,
        )

    def stop(self, *, metadata_updates: Optional[dict[str, Any]] = None) -> str:
        if self._active:
            self.db.finalize_telnet_capture_session(
                self.capture_id,
                metadata_updates=metadata_updates,
            )
            self._active = False
        return self.capture_id


def import_raw_telnet_transcript(
    db: BotDatabase,
    lines_or_chunks: list[
        str
        | bytes
        | tuple[float, str, bool]
        | tuple[float, str, bool, str]
    ],
    *,
    capture_id: Optional[str] = None,
    label: str = "imported_telnet_transcript",
    source: str = "log_import",
    provenance: str = "captured_raw",
    initial_state: Optional[dict[str, Any]] = None,
    initial_room: Optional[dict[str, Any]] = None,
    default_step_dt: float = 0.05,
    extra_secrets: Optional[list[str]] = None,
) -> str:
    """Persist MUD lines or RFC854 chunks; 4-tuples may mark inbound, outbound, or metadata."""
    for entry in lines_or_chunks:
        if not isinstance(entry, tuple):
            continue
        if len(entry) not in (3, 4):
            raise ValueError("Transcript tuples must contain 3 or 4 values")
        if len(entry) == 4 and entry[3] not in {"inbound", "outbound", "metadata"}:
            raise ValueError(f"Unsupported transcript direction: {entry[3]!r}")

    cid = capture_id or f"cap_{uuid.uuid4().hex[:10]}"
    secrets = list(extra_secrets or [])
    db.create_telnet_capture_session(
        cid,
        label=label,
        source=source,
        provenance=provenance,
        timing_mode="recorded_deltas",
        initial_state=initial_state or {},
        initial_room=initial_room or {},
    )
    rel_ts = 0.0
    for idx, entry in enumerate(lines_or_chunks, start=1):
        if isinstance(entry, bytes):
            decoded = entry.decode("utf-8", errors="replace")
            scrubbed = scrub_log_text(redact_secrets(decoded, secrets), extra_secrets=secrets)
            raw_b64 = (
                base64.b64encode(scrubbed.encode("utf-8")).decode("ascii")
                if scrubbed != decoded
                else base64.b64encode(entry).decode("ascii")
            )
            rel_ts += default_step_dt
            db.append_telnet_capture_event(
                cid,
                seq=idx,
                rel_ts_sec=round(rel_ts, 4),
                direction="raw_bytes_chunk",
                raw_ansi=scrubbed,
                plain_text=strip_ansi(scrubbed),
                raw_b64=raw_b64,
                is_prompt_hint=False,
                commit=False,
            )
        elif isinstance(entry, tuple):
            if len(entry) == 3:
                dt, raw_str, p_hint = entry
                direction = "inbound"
            elif len(entry) == 4:
                dt, raw_str, p_hint, direction = entry
                if direction not in {"inbound", "outbound", "metadata"}:
                    raise ValueError(f"Unsupported transcript direction: {direction!r}")
            else:
                raise ValueError("Transcript tuples must contain 3 or 4 values")
            rel_ts = float(dt)
            scrubbed = scrub_log_text(redact_secrets(str(raw_str), secrets), extra_secrets=secrets)
            db.append_telnet_capture_event(
                cid,
                seq=idx,
                rel_ts_sec=round(rel_ts, 4),
                direction=direction,
                raw_ansi=scrubbed,
                plain_text=strip_ansi(scrubbed),
                is_prompt_hint=bool(p_hint),
                commit=False,
            )
        else:
            rel_ts += default_step_dt
            raw_str = str(entry)
            scrubbed = scrub_log_text(redact_secrets(raw_str, secrets), extra_secrets=secrets)
            plain = strip_ansi(scrubbed)
            p_hint = looks_like_prompt(plain.strip())
            db.append_telnet_capture_event(
                cid,
                seq=idx,
                rel_ts_sec=round(rel_ts, 4),
                direction="inbound",
                raw_ansi=scrubbed,
                plain_text=plain,
                is_prompt_hint=p_hint,
                commit=False,
            )
    db.conn.commit()
    db.finalize_telnet_capture_session(cid)
    return cid


# ----------------------------------------------------------------------
# 2. Configurable Stateful Simulated Dawn of Demise Server
# ----------------------------------------------------------------------
@dataclass
class SimMob:
    name: str
    keywords: list[str]
    level: int
    hp: int
    hp_max: int
    avg_dmg: int = 8
    max_dmg: int = 14
    xp_value: int = 120
    attack_verb: str = "slashes"
    aggressive: bool = False
    stuns: bool = False
    disarms: bool = False
    is_boss: bool = False
    is_npc_clerk: bool = False
    clerk_phrase: str = ""
    is_shopkeeper: bool = False
    is_trainer: bool = False
    shop_inventory: list[dict[str, Any]] = field(default_factory=list)
    loot_items: list[str] = field(default_factory=list)
    gold_coins: int = 25


@dataclass
class SimExit:
    direction: str
    to_vnum: int
    is_door: bool = False
    is_closed: bool = False
    is_locked: bool = False
    key_name: str = ""
    blocked_message: str = ""
    conditional_message: str = ""


@dataclass
class SimRoom:
    vnum: int
    title: str
    area: str
    description: str
    exits: dict[str, SimExit] = field(default_factory=dict)
    mobs: list[SimMob] = field(default_factory=list)
    items_on_floor: list[str] = field(default_factory=list)
    is_dark: bool = False
    is_no_combat: bool = False
    is_limbo: bool = False


@dataclass
class SimItem:
    name: str
    keyword: str
    item_type: str = "weapon"  # weapon | armor | light | food | water | potion | scroll | bag | key | corpse
    slot: str = "wield"
    level: int = 1
    hitroll: int = 0
    damroll: int = 0
    ac: int = 0
    hp_bonus: int = 0
    spell: str = ""
    identified: bool = True
    price_copper: int = 100
    contents: list[str] = field(default_factory=list)


class SimulatedMudWorld:
    """In-memory SMAUG / Dawn of Demise MUD server driven solely behind CommandGate."""

    def __init__(
        self,
        *,
        seed: Optional[int] = None,
        clock: Optional[FakeClock] = None,
        latency_range: tuple[float, float] = (0.01, 0.04),
        pager_chunk_size: int = 4,
        chaos_mode: bool = False,
        initial_char: Optional[dict[str, Any]] = None,
    ) -> None:
        self.seed = seed
        self.rng = random.Random(seed)
        self.clock = clock or FakeClock()
        self.latency_range = latency_range
        self.pager_chunk_size = max(2, int(pager_chunk_size))
        self.chaos_mode = bool(chaos_mode)

        c = dict(initial_char or {})
        self.char_name: str = str(c.get("name", "Loriska"))
        self.race: str = str(c.get("race", "Vampire"))
        self.class_name: str = str(c.get("class_name", "Vampire"))
        self.level: int = int(c.get("level", 5))
        self.hp: int = int(c.get("hp", 180))
        self.hp_max: int = int(c.get("hp_max", 180))
        self.mana: int = int(c.get("mana", 120))
        self.mana_max: int = int(c.get("mana_max", 120))
        self.bp: int = int(c.get("bp", 45))
        self.bp_max: int = int(c.get("bp_max", 50))
        self.mv: int = int(c.get("mv", 160))
        self.mv_max: int = int(c.get("mv_max", 160))
        self.xp: int = int(c.get("xp", 1200))
        self.xp_needed: int = int(c.get("xp_needed", 2500))
        self.alignment: int = int(c.get("alignment", -650))
        self.mental_state: int = int(c.get("mental_state", 0))
        self.gold: int = int(c.get("gold", 50))
        self.silver: int = int(c.get("silver", 12))
        self.copper: int = int(c.get("copper", 30))
        self.practices: int = int(c.get("practices", 3))
        self.trains: int = int(c.get("trains", 1))
        self.position: str = str(c.get("position", "standing"))
        self.hungry_ticks: int = int(c.get("hungry_ticks", 0))
        self.thirsty_ticks: int = int(c.get("thirsty_ticks", 0))
        self.stunned_rounds: int = 0
        self.hallucinating: bool = bool(c.get("hallucinating", False))
        self.sleep_fever: bool = bool(c.get("sleep_fever", False))
        self.trainer_cap_skills: set[str] = set()
        self.active_skills: dict[str, int] = dict(
            c.get(
                "skills",
                {
                    "slash": 75,
                    "dodge": 60,
                    "parry": 55,
                    "enhanced damage": 40,
                    "cure light": 70,
                    "armor": 70,
                    "identify": 80,
                    "tend mind": 75,
                    "feed": 75,
                },
            )
        )
        self.affects: list[str] = list(c.get("affects", []))
        self.equipped: dict[str, SimItem] = {}
        self.inventory: list[SimItem] = []
        self.learned_help_lines: dict[str, list[str]] = {}
        self.active_quest: Optional[dict[str, Any]] = None
        self.completed_quests: list[str] = []

        self.rooms: dict[int, SimRoom] = {}
        self.current_vnum: int = int(c.get("room_vnum", 3001))
        self.recall_vnum: int = 3001
        self.fighting_mob: Optional[SimMob] = None
        self.corpse_vnum: Optional[int] = None
        self.corpse_items: list[SimItem] = []
        self.death_count: int = 0
        self.recall_menu_only: bool = bool(c.get("recall_menu_only", False))
        self.inventory_max: int = int(c.get("inventory_max", 20))
        self.dod_affect_none_msg: bool = bool(c.get("dod_affect_none_msg", False))
        self.commands_received: list[str] = []
        self._pending_pager_lines: list[str] = []
        self._target_brain: Optional[BotBrain] = None
        self._scripted_events: list[tuple[int, list[str]]] = []

    def bind_brain(self, brain: BotBrain) -> None:
        self._target_brain = brain
        brain.bind_simulation_transport(self.transport_send)

    def add_room(self, room: SimRoom) -> None:
        self.rooms[room.vnum] = room

    def schedule_server_lines(self, after_cmd_count: int, lines: list[str]) -> None:
        self._scripted_events.append((after_cmd_count, list(lines)))

    def format_prompt(self, *, wrapped: bool = False) -> str:
        res1_lbl = "bp" if self.class_name.lower() in ("vampire", "demon") else "mana"
        res1_cur = self.bp if res1_lbl == "bp" else self.mana
        res1_max = self.bp_max if res1_lbl == "bp" else self.mana_max
        res2_lbl = "mana" if res1_lbl == "bp" else "bp"
        res2_cur = self.mana if res2_lbl == "mana" else self.bp
        res2_max = self.mana_max if res2_lbl == "mana" else self.bp_max
        pos_word = "Fighting" if self.fighting_mob is not None else self.position.title()
        if self.fighting_mob is not None:
            pct = self.fighting_mob.hp / max(1, self.fighting_mob.hp_max)
            cond = (
                "in excellent condition"
                if pct > 0.90
                else ("has a few scratches" if pct > 0.65 else ("has quite a few wounds" if pct > 0.30 else "is awful condition"))
            )
            return (
                f"<BOTF|{self.hp}/{self.hp_max}hp {res1_cur}/{res1_max}{res1_lbl} "
                f"{res2_cur}/{res2_max}{res2_lbl} {self.mv}/{self.mv_max}mv "
                f"{self.alignment} {self.xp}/{self.xp_needed} day Opp:{cond} Room:{self.current_vnum}>"
            )
        return (
            f"[BOT|{self.hp}/{self.hp_max}hp {res1_cur}/{res1_max}{res1_lbl} "
            f"{res2_cur}/{res2_max}{res2_lbl} {self.mv}/{self.mv_max}mv "
            f"{self.alignment} {self.xp}/{self.xp_needed} day Room:{self.current_vnum}]>"
        )

    def _has_lit_light(self) -> bool:
        lt = self.equipped.get("light")
        return lt is not None

    def _room_render_lines(self, vnum: int) -> list[str]:
        rm = self.rooms.get(vnum)
        if rm is None:
            return ["Void", "Nothingness.", "[Exits: none]"]
        if rm.is_dark and not self._has_lit_light():
            return ["It is pitch black ... ", "[Exits: none]"]
        ex_names = " ".join(sorted(rm.exits.keys())) or "none"
        lines = [
            f"\x1b[1;36m{rm.title}\x1b[0m",
            rm.description,
            f"[Exits: {ex_names}]",
        ]
        for it in rm.items_on_floor:
            lines.append(f"     {it} lies here.")
        if self.corpse_vnum == vnum:
            lines.append(f"     The corpse of {self.char_name} lies here.")
        for m in rm.mobs:
            lines.append(f"     {m.name} is here.")
        return lines

    async def transport_send(self, command: str) -> None:
        if self._target_brain is None:
            raise SimulationIsolationError("SimulatedMudWorld has no bound BotBrain")
        assert_simulation_sandbox_isolated(self._target_brain)

        cmd_clean = str(command or "").strip()
        self.commands_received.append(cmd_clean)

        # Deterministic/seeded latency & clock progression
        lo, hi = self.latency_range
        jitter = self.rng.uniform(lo, hi) if hi > lo else lo
        self.clock.advance(jitter)

        # Natural SMAUG pulse regeneration when resting/sleeping out of combat
        low_head = cmd_clean.lower().split()[0] if cmd_clean else ""
        if self.position in ("resting", "sleeping") and self.fighting_mob is None and low_head not in ("rest", "sleep"):
            self.hp = min(self.hp_max, self.hp + 30)
            self.mana = min(self.mana_max, self.mana + 18)
            self.mv = min(self.mv_max, self.mv + 25)

        lines = self._process_command(cmd_clean)

        # Deliver lines asynchronously so CommandGate _PendingCapture waits & resolves cleanly
        async def _deliver() -> None:
            await asyncio.sleep(0)
            if self._target_brain is None:
                return
            for ln in lines:
                plain = strip_ansi(ln)
                is_p = looks_like_prompt(plain.strip())
                self._target_brain.on_incoming_line(ln, plain, is_prompt_hint=is_p)

        asyncio.create_task(_deliver())

    def _finish_with_prompt(self, body_lines: list[str]) -> list[str]:
        # Handle simulated pager for large command outputs
        if len(body_lines) > 12 and self._pending_pager_lines == []:
            head = body_lines[: self.pager_chunk_size]
            self._pending_pager_lines = body_lines[self.pager_chunk_size :]
            return head + ["[ Press Return to continue ]"]
        out = list(body_lines)
        # Check scripted hazard/tell injections
        cmd_idx = len(self.commands_received)
        remaining: list[tuple[int, list[str]]] = []
        for target_idx, extra in self._scripted_events:
            if cmd_idx >= target_idx:
                out.extend(extra)
            else:
                remaining.append((target_idx, extra))
        self._scripted_events = remaining
        out.append(self.format_prompt())
        return out

    def _process_command(self, cmd_clean: str) -> list[str]:
        if cmd_clean == "" and self._pending_pager_lines:
            chunk = self._pending_pager_lines[: self.pager_chunk_size]
            self._pending_pager_lines = self._pending_pager_lines[self.pager_chunk_size :]
            if self._pending_pager_lines:
                return chunk + ["[ Press Return to continue ]"]
            return chunk + [self.format_prompt()]

        low = cmd_clean.lower()
        parts = low.split()
        verb = parts[0] if parts else ""
        arg = cmd_clean[len(verb) :].strip() if verb else ""

        # Stun check prevents movement/skills/flee
        if self.stunned_rounds > 0 and verb in (
            "flee",
            "cast",
            "c",
            "kill",
            "k",
            "bash",
            "kick",
            "north",
            "south",
            "east",
            "west",
            "up",
            "down",
            "n",
            "s",
            "e",
            "w",
            "u",
            "d",
        ):
            self.stunned_rounds -= 1
            round_lines = ["You are too stunned to do that!"]
            if self.fighting_mob is not None:
                round_lines.extend(self._execute_mob_counterattack(self.fighting_mob, allow_stun=False))
            return self._finish_with_prompt(round_lines)

        # Chaos-mode random server concentration drop (deterministic under seed)
        if self.chaos_mode and verb in ("cast", "c") and self.rng.random() < 0.25:
            return self._finish_with_prompt(["You lost your concentration."])

        # Direction handling
        dir_canon = _DIR_ABBREV.get(low, low)
        if dir_canon in _REVERSE_DIRS:
            return self._finish_with_prompt(self._do_move(dir_canon))

        if verb in ("look", "l"):
            if not arg:
                return self._finish_with_prompt(self._room_render_lines(self.current_vnum))
            rm = self.rooms.get(self.current_vnum)
            if rm:
                for m in rm.mobs:
                    if any(arg.lower() in k.lower() for k in m.keywords) or arg.lower() in m.name.lower():
                        return self._finish_with_prompt([f"{m.name} is here, level {m.level}."])
            return self._finish_with_prompt(["You do not see that here."])

        if verb == "where":
            rm = self.rooms.get(self.current_vnum)
            area = rm.area if rm else "Midgaard"
            title = rm.title if rm else "Recall Altar"
            return self._finish_with_prompt(
                [
                    f"Players near you in {area}:",
                    f"{self.char_name:<15} {title}",
                ]
            )

        if verb == "score":
            tot_cp = self.gold * 100 + self.silver * 10 + self.copper
            res_line = (
                f"Blood Points: {self.bp}/{self.bp_max}   Mana: {self.mana}/{self.mana_max}"
                if self.class_name.lower() in ("vampire", "demon")
                else f"Mana: {self.mana}/{self.mana_max}   Move: {self.mv}/{self.mv_max}"
            )
            return self._finish_with_prompt(
                [
                    f"Score for {self.char_name}",
                    f"Name: {self.char_name:<14} Class: {self.class_name:<12} Race: {self.race}",
                    f"Level: {self.level:<13} Alignment: {self.alignment:<9} Armor Class: -20",
                    "Strength: 18   Dexterity: 16   Constitution: 17",
                    "Intelligence: 15   Wisdom: 15   Charisma: 14   Luck: 14",
                    f"Hitroll: +6   Damroll: +7   Mental state: {self.mental_state}",
                    f"Hitpoints: {self.hp}/{self.hp_max}   {res_line}   Movement: {self.mv}/{self.mv_max}",
                    f"Practices: {self.practices}   Trains: {self.trains}   Exp: {self.xp}",
                    f"Gold: {self.gold}   Silver: {self.silver}   Copper: {self.copper}   Total Copper: {tot_cp}",
                    f"Position: {self.position}",
                ]
            )

        if verb in ("equipment", "eq"):
            eq_lines = ["You are using:"]
            if not self.equipped:
                eq_lines.append("Nothing.")
            else:
                for slot, item in self.equipped.items():
                    slot_disp = "used as light" if slot == "light" else ("wielded" if slot == "wield" else slot)
                    eq_lines.append(f"<{slot_disp}> {item.name}")
            return self._finish_with_prompt(eq_lines)

        if verb in ("inventory", "inv", "i"):
            inv_lines = [f"You are carrying ({len(self.inventory)}/{self.inventory_max}) Weight: {len(self.inventory) * 4} (max 200):"]
            if not self.inventory:
                inv_lines.append("  Nothing.")
            else:
                for it in self.inventory:
                    inv_lines.append(f"  {it.name}")
            return self._finish_with_prompt(inv_lines)

        if verb in ("affects", "affect"):
            if not self.affects:
                msg = "No cantrip or skill affects you." if self.dod_affect_none_msg else "You are not affected by anything."
                return self._finish_with_prompt([msg])
            return self._finish_with_prompt(["You are affected by:"] + [f"Spell: {a}" for a in self.affects])

        if verb in ("practice", "prac"):
            prac_lines = ["[SKILLS]"]
            for sname, pct in sorted(self.active_skills.items()):
                prac_lines.append(f"  {sname:<22} {pct:3d}%  (adept 75%)")
            prac_lines.append(f"You have {self.practices} practice sessions left.")
            if arg:
                sname = arg.strip("'\"").lower()
                rm = self.rooms.get(self.current_vnum)
                has_trainer = bool(rm and any(m.is_trainer for m in rm.mobs))
                if not has_trainer:
                    return self._finish_with_prompt(["You can't do that here — find a guildmaster."])
                if self.practices <= 0:
                    return self._finish_with_prompt(["You have no practice sessions left."])
                cur = self.active_skills.get(sname, 0)
                if cur >= 75 or sname in self.trainer_cap_skills:
                    return self._finish_with_prompt([f"I have taught you everything I can about {sname}; you'll have to practice it on your own."])
                self.practices -= 1
                new_pct = min(75, cur + 20)
                self.active_skills[sname] = new_pct
                return self._finish_with_prompt([f"You practice {sname}. ({new_pct}%)", f"You have {self.practices} practice sessions left."])
            return self._finish_with_prompt(prac_lines)

        if verb == "train":
            rm = self.rooms.get(self.current_vnum)
            has_trainer = bool(rm and any(m.is_trainer for m in rm.mobs))
            if not has_trainer:
                return self._finish_with_prompt(["You can't do that here."])
            if self.trains <= 0:
                return self._finish_with_prompt(["You have no training sessions left."])
            self.trains -= 1
            return self._finish_with_prompt([f"Your {arg or 'strength'} increases!"])

        if verb == "stand":
            if self.position == "standing":
                return self._finish_with_prompt(["You are already standing."])
            self.position = "standing"
            return self._finish_with_prompt(["You stand up."])

        if verb == "wake":
            if self.position == "standing":
                return self._finish_with_prompt(["You are already awake."])
            self.position = "resting"
            return self._finish_with_prompt(["You wake and sit up."])

        if verb == "rest":
            self.position = "resting"
            self.hp = min(self.hp_max, self.hp + max(15, self.hp_max // 3))
            self.mana = min(self.mana_max, self.mana + 20)
            self.mv = min(self.mv_max, self.mv + 30)
            return self._finish_with_prompt(["You sit down and rest your tired bones."])

        if verb == "sleep":
            if self.sleep_fever:
                return self._finish_with_prompt(["Your fever prevents you from sleeping."])
            self.position = "sleeping"
            self.hp = min(self.hp_max, self.hp + max(25, self.hp_max // 2))
            rm = self.rooms.get(self.current_vnum)
            if rm and rm.is_no_combat:
                self.mental_state = 0
            return self._finish_with_prompt(["You go to sleep."])

        if verb in ("recall", "/", "myrlith"):
            if self.fighting_mob is not None:
                return self._finish_with_prompt(["No way! You are still fighting!"])
            if verb == "recall" and self.recall_menu_only:
                return self._finish_with_prompt(
                    [
                        "Possible recall locations:",
                        "  1 -- Hilorex",
                        "  2 -- Blackmoor Square",
                        "",
                        "Recall point set to: Hilorex",
                    ]
                )
            self.current_vnum = self.recall_vnum
            self.mv = max(0, self.mv - (0 if verb == "myrlith" else 10))
            return self._finish_with_prompt(self._room_render_lines(self.current_vnum))

        if verb == "eat":
            item = self._pop_inventory_match(arg, item_type="food")
            if item is None:
                return self._finish_with_prompt(["You aren't carrying any food like that."])
            self.hungry_ticks = 0
            return self._finish_with_prompt([f"You eat {item.name}.", "You are full."])

        if verb == "drink":
            item = self._pop_inventory_match(arg, item_type="water")
            if item is None:
                return self._finish_with_prompt(["You don't have any water like that."])
            self.thirsty_ticks = 0
            return self._finish_with_prompt([f"You drink water from {item.name}.", "You are no longer thirsty."])

        if verb == "quaff":
            item = self._pop_inventory_match(arg, item_type="potion")
            if item is None:
                return self._finish_with_prompt(["You do not have that potion."])
            heal_amt = 65
            self.hp = min(self.hp_max, self.hp + heal_amt)
            return self._finish_with_prompt([f"You quaff {item.name}.", "A warm feeling fills your body.", f"You recover {heal_amt} hitpoints."])

        if verb == "recite":
            item = self._pop_inventory_match(arg, item_type="scroll")
            if item is None:
                return self._finish_with_prompt(["You don't have that scroll."])
            if "recall" in item.keyword or "recall" in item.name.lower():
                self.current_vnum = self.recall_vnum
                self.fighting_mob = None
                return self._finish_with_prompt([f"You recite {item.name}."] + self._room_render_lines(self.current_vnum))
            self.hp = min(self.hp_max, self.hp + 50)
            return self._finish_with_prompt([f"You recite {item.name}.", "A warm feeling fills your body."])

        if verb == "wear" and arg.strip().lower() == "all":
            worn_msgs: list[str] = []
            remaining_inv: list[SimItem] = []
            for item in self.inventory:
                if item.item_type not in ("weapon", "armor", "light"):
                    remaining_inv.append(item)
                    continue
                slot = item.slot or ("wield" if item.item_type == "weapon" else ("light" if item.item_type == "light" else "body"))
                if item.item_type == "light":
                    slot = "light"
                if slot in self.equipped:
                    remaining_inv.append(item)
                    continue
                self.equipped[slot] = item
                if slot == "wield":
                    worn_msgs.append(f"You wield {item.name}.")
                elif slot == "light":
                    worn_msgs.append(f"You hold {item.name} as a light.")
                else:
                    worn_msgs.append(f"You wear {item.name} on your {slot}.")
            self.inventory = remaining_inv
            if not worn_msgs:
                worn_msgs.append("You aren't carrying anything you can wear.")
            return self._finish_with_prompt(worn_msgs)

        if verb in ("wear", "wield", "hold"):
            item = self._pop_inventory_match(arg.strip().strip("'\""))
            if item is None:
                return self._finish_with_prompt(["You do not have that item."])
            slot = item.slot or ("wield" if verb == "wield" else ("hold" if verb == "hold" else "body"))
            if item.item_type == "light":
                slot = "light"
            old = self.equipped.get(slot)
            if old is not None:
                self.inventory.append(old)
            self.equipped[slot] = item
            msg = (
                f"You wield {item.name}."
                if slot == "wield"
                else (f"You hold {item.name} as a light." if slot == "light" else f"You wear {item.name} on your {slot}.")
            )
            return self._finish_with_prompt([msg])

        if verb in ("remove", "rem"):
            q = arg.strip().lower()
            found_slot = None
            for sl, it in self.equipped.items():
                if not q or q == it.keyword.lower() or q in it.name.lower() or q == sl.lower():
                    found_slot = sl
                    break
            if found_slot is None:
                return self._finish_with_prompt(["You are not using that item."])
            removed = self.equipped.pop(found_slot)
            self.inventory.append(removed)
            return self._finish_with_prompt([f"You stop using {removed.name}."])

        if verb == "put":
            # `put <item> <bag>`
            toks = arg.split()
            if len(toks) >= 2:
                item_kw = toks[0]
                bag_kw = toks[-1]
                bag = self._find_inventory_match(bag_kw, item_type="bag")
                if bag is not None:
                    item = self._pop_inventory_match(item_kw)
                    if item is not None:
                        bag.contents.append(item.name)
                        return self._finish_with_prompt([f"You put {item.name} in {bag.name}."])
            return self._finish_with_prompt(["Put what in where?"])

        if verb == "get":
            rm = self.rooms.get(self.current_vnum)
            if "corpse" in low and rm and self.corpse_vnum == self.current_vnum:
                got_lines = []
                for cit in self.corpse_items:
                    self.inventory.append(cit)
                    got_lines.append(f"You get {cit.name} from the corpse of {self.char_name}.")
                self.corpse_items.clear()
                self.corpse_vnum = None
                return self._finish_with_prompt(got_lines or [f"The corpse of {self.char_name} is empty."])
            if rm and rm.items_on_floor and arg:
                q = arg.strip().lower()
                for idx, fl_name in enumerate(rm.items_on_floor):
                    if q in fl_name.lower():
                        if len(self.inventory) >= self.inventory_max:
                            return self._finish_with_prompt([f"{fl_name}: you can't carry that many items."])
                        rm.items_on_floor.pop(idx)
                        is_food = any(w in fl_name.lower() for w in ("fig", "bread", "plum", "food", "biscuit", "berry", "ration"))
                        self.inventory.append(
                            SimItem(
                                name=fl_name,
                                keyword=q,
                                item_type="food" if is_food else "misc",
                            )
                        )
                        return self._finish_with_prompt([f"You get {fl_name}."])
            return self._finish_with_prompt(["You see nothing like that here."])

        if verb == "open":
            d = _DIR_ABBREV.get(arg.lower(), arg.lower())
            rm = self.rooms.get(self.current_vnum)
            ex = rm.exits.get(d) if rm else None
            if ex is None or not ex.is_door:
                return self._finish_with_prompt(["You see no door there."])
            if ex.is_locked:
                return self._finish_with_prompt(["It is locked."])
            ex.is_closed = False
            return self._finish_with_prompt(["You open the door."])

        if verb == "unlock":
            d = _DIR_ABBREV.get(arg.lower(), arg.lower())
            rm = self.rooms.get(self.current_vnum)
            ex = rm.exits.get(d) if rm else None
            if ex is None or not ex.is_locked:
                return self._finish_with_prompt(["It is not locked."])
            has_key = any(
                (not ex.key_name or ex.key_name.lower() in it.name.lower() or it.keyword.lower() in ex.key_name.lower())
                for it in self.inventory
                if it.item_type == "key" or "key" in it.name.lower()
            )
            if not has_key:
                return self._finish_with_prompt(["You lack the key."])
            ex.is_locked = False
            return self._finish_with_prompt(["*Click*"])

        if verb == "list":
            rm = self.rooms.get(self.current_vnum)
            sk = next((m for m in (rm.mobs if rm else []) if m.is_shopkeeper), None)
            if sk is None:
                return self._finish_with_prompt(["You can't do that here."])
            out = ["[Lv Price] Item"]
            for it in sk.shop_inventory:
                out.append(f"[{it.get('level', 1):2d} {it.get('price', 50):5d} gold] {it['name']}")
            return self._finish_with_prompt(out)

        if verb == "buy":
            rm = self.rooms.get(self.current_vnum)
            sk = next((m for m in (rm.mobs if rm else []) if m.is_shopkeeper), None)
            if sk is None:
                return self._finish_with_prompt(["You can't do that here."])
            for entry in sk.shop_inventory:
                if arg.lower() in entry["name"].lower() or arg.lower() == str(entry.get("keyword", "")).lower():
                    price_gp = int(entry.get("price", 50))
                    if self.gold < price_gp:
                        return self._finish_with_prompt(["You can't afford it."])
                    self.gold -= price_gp
                    self.inventory.append(
                        SimItem(
                            name=entry["name"],
                            keyword=entry.get("keyword", arg),
                            item_type=entry.get("item_type", "potion"),
                            slot=entry.get("slot", "hold"),
                            level=int(entry.get("level", 1)),
                            identified=True,
                            price_copper=price_gp * 100,
                        )
                    )
                    return self._finish_with_prompt([f"You buy {entry['name']} for {price_gp} gold coins."])
            return self._finish_with_prompt(["The shopkeeper doesn't sell that."])

        if verb in ("consider", "con"):
            rm = self.rooms.get(self.current_vnum)
            m = self._find_room_mob(rm, arg)
            if m is None:
                return self._finish_with_prompt(["Consider killing whom?"])
            diff = m.level - self.level
            if diff <= -2:
                msg = "Now where did that chicken go?"
            elif diff <= 0:
                msg = "You could kill him easily."
            elif diff <= 2:
                msg = "The perfect match!"
            else:
                msg = "Death will thank you for your gift."
            return self._finish_with_prompt([msg])

        if verb == "quests":
            if self.active_quest is None:
                return self._finish_with_prompt(["You are not currently on any quest."])
            return self._finish_with_prompt([f"Current quest: {self.active_quest['name']} ({self.active_quest.get('status', 'in_progress')})"])

        if verb == "say":
            rm = self.rooms.get(self.current_vnum)
            clerk = next((m for m in (rm.mobs if rm else []) if m.is_npc_clerk), None)
            if clerk is not None and (not clerk.clerk_phrase or clerk.clerk_phrase.lower() in arg.lower()):
                self.active_quest = {
                    "name": f"{clerk.name} errand",
                    "target": "A cave goblin",
                    "status": "in_progress",
                }
                return self._finish_with_prompt([
                    f"You say '{arg}'",
                    f"{clerk.name} says 'Please slay A cave goblin in Goblin Caves and return to me!'",
                ])
            return self._finish_with_prompt([f"You say '{arg}'"])

        if verb == "tell":
            # Format: `tell <npc> <phrase>`
            toks = arg.split(None, 1)
            if len(toks) == 2:
                npc_kw, phrase = toks[0].lower(), toks[1]
                rm = self.rooms.get(self.current_vnum)
                clerk = next((m for m in (rm.mobs if rm else []) if m.is_npc_clerk and any(npc_kw in k.lower() for k in m.keywords)), None)
                if clerk is not None:
                    self.active_quest = {
                        "name": f"{clerk.name} errand",
                        "target": "A cave goblin",
                        "status": "in_progress",
                    }
                    return self._finish_with_prompt([
                        f"You tell {clerk.name} '{phrase}'",
                        f"{clerk.name} tells you 'Please slay A cave goblin in Goblin Caves and return to me!'",
                    ])
            return self._finish_with_prompt(["They aren't here."])

        if verb in ("cast", "c"):
            return self._finish_with_prompt(self._do_cast(arg))

        if verb in ("kill", "k", "bash", "kick", "feed", "drain"):
            rm = self.rooms.get(self.current_vnum)
            if rm and rm.is_no_combat:
                return self._finish_with_prompt(["You can't fight in this sanctuary."])
            if self.fighting_mob is None:
                mob = self._find_room_mob(rm, arg)
                if mob is None:
                    return self._finish_with_prompt(["They aren't here."])
                self.fighting_mob = mob
                self.position = "fighting"
            return self._finish_with_prompt(self._do_combat_round(verb))

        if verb == "flee":
            if self.fighting_mob is None:
                return self._finish_with_prompt(["You aren't fighting anyone."])
            rm = self.rooms.get(self.current_vnum)
            exits = list(rm.exits.values()) if rm else []
            if self.chaos_mode and self.rng.random() < 0.25:
                out = ["PANIC! You couldn't escape!"]
                out.extend(self._execute_mob_counterattack(self.fighting_mob))
                return self._finish_with_prompt(out)
            self.fighting_mob = None
            self.position = "standing"
            passable = [e for e in exits if not e.is_closed and not e.is_locked and not e.blocked_message]
            if passable:
                chosen = self.rng.choice(passable)
                self.current_vnum = chosen.to_vnum
            return self._finish_with_prompt(["You flee head over heels!"] + self._room_render_lines(self.current_vnum))

        if verb == "help":
            topic = arg.strip("'\"").lower()
            if topic in self.learned_help_lines:
                return self._finish_with_prompt(self.learned_help_lines[topic])
            return self._finish_with_prompt([f"Help for '{topic or 'general'}': Type commands carefully."])

        return self._finish_with_prompt(["Huh?"])

    def _do_move(self, direction: str) -> list[str]:
        if self.position in ("resting", "sleeping", "sitting"):
            return ["Nah... You feel too relaxed..."]
        if self.fighting_mob is not None:
            return ["No way! You are still fighting!"]
        rm = self.rooms.get(self.current_vnum)
        if rm is None or direction not in rm.exits:
            return ["Alas, you cannot go that way."]
        ex = rm.exits[direction]
        if ex.blocked_message:
            return [ex.blocked_message]
        if ex.conditional_message:
            return [ex.conditional_message]
        if ex.is_closed:
            return ["The door is closed."]
        if ex.is_locked:
            return ["It is locked."]
        self.current_vnum = ex.to_vnum
        self.mv = max(0, self.mv - 2)
        lines = self._room_render_lines(self.current_vnum)
        dest_rm = self.rooms.get(self.current_vnum)
        if dest_rm and dest_rm.is_limbo:
            lines.append("You have been trapped in the Void!")
        elif dest_rm:
            aggro = next((m for m in dest_rm.mobs if m.aggressive), None)
            if aggro is not None:
                self.fighting_mob = aggro
                self.position = "fighting"
                lines.append(f"{aggro.name} screams and attacks!")
                lines.extend(self._execute_mob_counterattack(aggro))
        return lines

    def _do_cast(self, arg: str) -> list[str]:
        # Parse `'spell' target` or `spell target`
        m = re.match(r"^\s*['\"]([^'\"]+)['\"](?:\s+(.+))?$", arg)
        if m:
            spell_name = m.group(1).strip().lower()
            target_str = (m.group(2) or "").strip()
        else:
            toks = arg.strip().split(None, 1)
            spell_name = toks[0].lower() if toks else ""
            target_str = toks[1].strip() if len(toks) > 1 else ""

        if self.class_name.lower() in ("vampire", "demon"):
            if self.bp < 5:
                return ["Not enough blood to cast that."]
            self.bp -= 5
        else:
            if self.mana < 15:
                return ["You don't have enough mana."]
            self.mana -= 15

        if spell_name in ("heal", "cure light", "cure serious", "cure critical"):
            amt = 45 if "heal" in spell_name else 25
            self.hp = min(self.hp_max, self.hp + amt)
            out = ["Your wounds mend and your pain ebbs slightly.", f"You recover {amt} hitpoints."]
            if self.fighting_mob is not None:
                out.extend(self._execute_mob_counterattack(self.fighting_mob))
            return out

        if spell_name in ("armor", "bless", "sanctuary"):
            if spell_name not in self.affects:
                self.affects.append(spell_name)
            return [f"You feel armored." if spell_name == "armor" else f"You feel righteous."]

        if spell_name == "tend mind":
            self.mental_state = 0
            return ["Your mind clears and steadies."]

        if spell_name == "identify":
            item = self._find_inventory_match(target_str)
            if item is None:
                return ["You do not have that item."]
            item.identified = True
            return [
                f"Object '{item.name}' is type {item.item_type}.",
                f"Its weight is 5, value is {item.price_copper}, and level is {item.level}.",
                f"Wear locations: {item.slot or 'wield'}",
                f"Affects hitroll by {item.hitroll}.",
                f"Affects damroll by {item.damroll}.",
                f"Affects armor class by {item.ac}.",
            ]

        if spell_name in ("word of recall", "recall"):
            self.current_vnum = self.recall_vnum
            self.fighting_mob = None
            self.position = "standing"
            return self._room_render_lines(self.current_vnum)

        if spell_name == "create food":
            rm = self.rooms.get(self.current_vnum)
            food_name = "A (Magical) delicious fig"
            if rm is not None:
                rm.items_on_floor.append(food_name)
            return [f"{food_name} suddenly appears."]

        if self.fighting_mob is not None or target_str:
            rm = self.rooms.get(self.current_vnum)
            if self.fighting_mob is None and target_str:
                mob = self._find_room_mob(rm, target_str)
                if mob is not None:
                    self.fighting_mob = mob
                    self.position = "fighting"
            return self._do_combat_round(f"cast '{spell_name}'")

        return ["You utter the words cleanly."]

    def _do_combat_round(self, action_verb: str) -> list[str]:
        mob = self.fighting_mob
        if mob is None:
            return ["They aren't here."]
        out: list[str] = []
        base_dmg = 22 + self.level * 4
        if action_verb in ("feed", "drain"):
            self.bp = min(self.bp_max, self.bp + 12)
            base_dmg = max(14, base_dmg // 2)
            out.append(f"You drain life energy from {mob.name}!")
        dmg = base_dmg + (self.rng.randint(-4, 6) if self.chaos_mode else 0)
        mob.hp -= max(1, dmg)
        if mob.hp <= 0:
            out.append(f"Your slash *** ANNIHILATE *** {mob.name}!")
            out.append(f"{mob.name} is DEAD!!")
            out.append(f"You receive {mob.xp_value} experience points.")
            self.xp += mob.xp_value
            if mob.gold_coins > 0:
                self.gold += mob.gold_coins
                out.append(f"You get {mob.gold_coins} gold pieces from the corpse of {mob.name}.")
            for li in mob.loot_items:
                self.inventory.append(SimItem(name=li, keyword=li.split()[-1], item_type="weapon", identified=False))
                out.append(f"You get {li} from the corpse of {mob.name}.")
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
        out: list[str] = []
        dmg = self.rng.randint(max(1, mob.avg_dmg - 3), mob.max_dmg) if self.chaos_mode else mob.avg_dmg
        self.hp -= dmg
        out.append(f"{mob.name}'s blow {mob.attack_verb} you for {dmg} damage!")
        if allow_stun and mob.stuns and self.stunned_rounds == 0 and (not self.chaos_mode or self.rng.random() < 0.7):
            self.stunned_rounds = 1
            out.append(f"{mob.name}'s heavy strike strikes hard, leaving you stunned!")
        if self.hp <= 0:
            self.death_count += 1
            out.append("You have been KILLED!!")
            out.append("...Everything begins to fade to black.")
            self.corpse_vnum = self.current_vnum
            self.corpse_items = list(self.inventory)
            self.inventory.clear()
            self.fighting_mob = None
            self.stunned_rounds = 0
            self.position = "standing"
            self.current_vnum = self.recall_vnum
            self.hp = max(25, self.hp_max // 3)
        return out

    def _find_room_mob(self, rm: Optional[SimRoom], query: str) -> Optional[SimMob]:
        if rm is None:
            return None
        q = query.strip().lower()
        for m in rm.mobs:
            if not q or any(q == k.lower() or q in k.lower() for k in m.keywords) or q in m.name.lower():
                return m
        return None

    def _find_inventory_match(self, query: str, *, item_type: Optional[str] = None) -> Optional[SimItem]:
        q = query.strip().lower()
        for it in self.inventory:
            if item_type and it.item_type != item_type:
                continue
            if not q or q == it.keyword.lower() or q in it.name.lower():
                return it
        return None

    def _pop_inventory_match(self, query: str, *, item_type: Optional[str] = None) -> Optional[SimItem]:
        q = query.strip().lower()
        for i, it in enumerate(self.inventory):
            if item_type and it.item_type != item_type:
                continue
            if not q or q == it.keyword.lower() or q in it.name.lower():
                return self.inventory.pop(i)
        return None


# ----------------------------------------------------------------------
# 3. Evaluator & Anomaly Detector
# ----------------------------------------------------------------------
class SimulationEvaluator:
    """Evaluates replay/simulation traces for parser, safety, and loop anomalies."""

    @staticmethod
    def evaluate_brain_trace(
        *,
        brain: BotBrain,
        steps: list[dict[str, Any]],
        world: Optional[SimulatedMudWorld] = None,
        allow_unknown_lines: int = 0,
        allow_death: bool = False,
        max_repeat_same_cmd: int = 5,
        max_decision_loop_len: int = 6,
    ) -> list[dict[str, Any]]:
        anomalies: list[dict[str, Any]] = []

        if brain.panel_alert == "PROMPT FORMAT NOT RECOGNISED":
            anomalies.append({"kind": "unrecognised_prompt", "detail": "Prompt format not recognised"})

        unk_count = brain.db.get_unknown_lines_distinct_count(unresolved_only=True)
        if unk_count > allow_unknown_lines:
            rows = brain.db.conn.execute(
                "SELECT plain_text FROM unknown_lines WHERE resolved = 0 LIMIT 5"
            ).fetchall()
            samples = [str(r["plain_text"]) for r in rows]
            anomalies.append(
                {
                    "kind": "unparsed_line",
                    "detail": f"unknown_lines={unk_count} > allowed={allow_unknown_lines}: {samples}",
                }
            )

        if world is not None:
            # Verify CommandGate exclusivity: every non-empty command must go through CommandGate
            # (empty "" strings are legitimate multi-page pager advances via _send_pager_advance)
            non_empty_cmds = [c for c in world.commands_received if str(c).strip() != ""]
            if len(non_empty_cmds) > int(brain.gate.transmit_count):
                anomalies.append(
                    {
                        "kind": "command_gate_bypass_attempt",
                        "detail": f"world_cmds={len(non_empty_cmds)} > gate_tx={brain.gate.transmit_count}",
                    }
                )
            if (not allow_death) and world.death_count > 0:
                anomalies.append(
                    {
                        "kind": "unexpected_death",
                        "detail": f"Character died unexpectedly {world.death_count} time(s)",
                    }
                )

        # Check repeated identical non-combat commands / decision loops across orchestrator steps
        streak_cmd = 0
        prev_cmd: Optional[str] = None
        decision_streak = 0
        prev_sig: Optional[tuple[Any, ...]] = None
        for st in steps:
            cmd = st.get("attempted_cmd")
            task = st.get("decision_task")
            pre_s = st.get("pre_state") or {}
            post_s = st.get("post_state") or {}
            if cmd and cmd == prev_cmd and not (pre_s.get("in_combat") or post_s.get("in_combat")):
                streak_cmd += 1
                if streak_cmd >= max_repeat_same_cmd:
                    anomalies.append(
                        {"kind": "repeated_action", "detail": f"Command {cmd!r} repeated {streak_cmd}x without state change"}
                    )
                    break
            else:
                streak_cmd = 1 if cmd else 0
                prev_cmd = cmd

            sig = (task, pre_s.get("room_vnum"), post_s.get("room_vnum"), pre_s.get("hp_cur"), post_s.get("hp_cur"))
            if task and task != "hunting" and sig == prev_sig:
                decision_streak += 1
                if decision_streak >= max_decision_loop_len:
                    anomalies.append(
                        {"kind": "decision_loop", "detail": f"Decision signature {sig!r} looped {decision_streak}x"}
                    )
                    break
            else:
                decision_streak = 1 if task else 0
                prev_sig = sig

        return anomalies


# ----------------------------------------------------------------------
# 4. Deterministic Replay Engine (Telnet Bytes & Captured Streams)
# ----------------------------------------------------------------------
class ReplayRunner:
    """Replays captured Telnet streams deterministically through production Brain/Parser/Planner."""

    @staticmethod
    def replay_capture(
        source_db: BotDatabase,
        capture_id: str,
        *,
        evaluate_planner: bool = True,
        expected: Optional[dict[str, Any]] = None,
        allow_unknown_lines: int = 0,
    ) -> dict[str, Any]:
        sess = source_db.get_telnet_capture_session(capture_id)
        if sess is None:
            raise ValueError(f"Unknown telnet capture_id: {capture_id!r}")
        events = source_db.get_telnet_capture_events(capture_id)

        sim_run_id = f"simrun_replay_{uuid.uuid4().hex[:10]}"
        source_db.start_sim_verification_run(
            sim_run_id,
            mode="replay",
            scenario_name=sess.get("label") or capture_id,
            capture_id=capture_id,
            seed=sess.get("seed"),
            provenance="replay",
            expected=expected or {},
        )

        fake_clock = FakeClock()
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                db_path=str(Path(td) / "replay_sandbox.db"),
                env_file=str(Path(td) / ".env.absent"),
                profiles_path=str(Path(td) / "profiles.absent.json"),
                credentials_path=str(Path(td) / "creds.absent.json"),
                non_combat_min_delay=0.0,
                non_combat_max_delay=0.0,
            )
            brain = BotBrain(cfg, clock=fake_clock, wall_clock=fake_clock, simulation_isolated=True)
            try:
                assert_simulation_sandbox_isolated(brain)
                brain.login.state = LoginState.LOGGED_IN
                brain.login._logged_in_event.set()
                brain.kill_switch_active = False

                # Restore captured initial snapshots if present
                init_st = sess.get("initial_state") or {}
                if init_st:
                    restored_fields = {
                        k: init_st[k]
                        for k in (
                            "char_name",
                            "class_name",
                            "race",
                            "level",
                            "hp_cur",
                            "hp_max",
                            "resource_type",
                            "resource_cur",
                            "resource_max",
                            "mv_cur",
                            "mv_max",
                            "xp_cur",
                            "xp_needed",
                            "position",
                            "room_vnum",
                            "room_title",
                            "room_area",
                            "room_key",
                        )
                        if init_st.get(k) is not None
                    }
                    if restored_fields:
                        brain.db.update_character_vitals(**restored_fields)

                telnet_decoder = TelnetLineClient(
                    on_line=lambda raw, plain, p_hint: brain.on_incoming_line(
                        raw, plain, is_prompt_hint=p_hint
                    )
                )

                recorded_steps: list[dict[str, Any]] = []
                last_rel_ts = 0.0
                for idx, ev in enumerate(events, start=1):
                    ev_ts = float(ev.get("rel_ts_sec") or 0.0)
                    if ev_ts > last_rel_ts:
                        fake_clock.advance(ev_ts - last_rel_ts)
                        last_rel_ts = ev_ts

                    pre_s = _compact_state_snapshot(brain.db)
                    source_direction = str(ev.get("direction") or "")
                    if source_direction == "raw_bytes_chunk" and ev.get("raw_b64"):
                        chunk = base64.b64decode(ev["raw_b64"])
                        telnet_decoder._feed_bytes(chunk)
                        if telnet_decoder._line_buf:
                            plain_tail = strip_ansi(
                                bytes(telnet_decoder._line_buf).decode("utf-8", errors="replace")
                            )
                            if looks_like_prompt(plain_tail):
                                telnet_decoder._emit_buffer(is_prompt_hint=True)
                    elif source_direction == "inbound":
                        brain.on_incoming_line(
                            ev.get("raw_ansi") or "",
                            ev.get("plain_text") or "",
                            is_prompt_hint=bool(ev.get("is_prompt_hint")),
                        )
                    elif source_direction not in {"outbound", "metadata"}:
                        raise ValueError(
                            f"Unsupported Telnet capture direction: {source_direction!r}"
                        )
                    post_s = _compact_state_snapshot(brain.db)

                    dec_task = None
                    dec_reason = None
                    if (
                        evaluate_planner
                        and source_direction in {"inbound", "raw_bytes_chunk"}
                        and ev.get("is_prompt_hint")
                    ):
                        plan = brain.planner.plan_next_task(brain.db.get_character_state())
                        dec_task = plan.task_type
                        dec_reason = plan.reason

                    step_rec = {
                        "seq": idx,
                        "source_direction": source_direction,
                        "sim_ts_sec": fake_clock(),
                        "input_line": ev.get("plain_text"),
                        "decision_task": dec_task,
                        "decision_reason": dec_reason,
                        "pre_state": pre_s,
                        "post_state": post_s,
                    }
                    recorded_steps.append(step_rec)
                    source_db.append_sim_verification_step(
                        sim_run_id,
                        seq=idx,
                        sim_ts_sec=fake_clock(),
                        input_line=ev.get("plain_text"),
                        parsed_events=[
                            {
                                "source_direction": source_direction,
                                "capture_seq": int(ev.get("seq") or idx),
                            }
                        ],
                        decision_task=dec_task,
                        decision_reason=dec_reason,
                        pre_state=pre_s,
                        post_state=post_s,
                        commit=False,
                    )

                source_db.conn.commit()
                final_state = _compact_state_snapshot(brain.db)
                defects = SimulationEvaluator.evaluate_brain_trace(
                    brain=brain,
                    steps=recorded_steps,
                    allow_unknown_lines=allow_unknown_lines,
                )

                checks_passed = 0
                checks_failed = 0
                exp = expected or {}
                for k, exp_v in exp.items():
                    act_v = final_state.get(k)
                    if act_v == exp_v:
                        checks_passed += 1
                    else:
                        checks_failed += 1
                        defects.append(
                            {
                                "kind": "incorrect_state_transition",
                                "detail": f"Expected {k}={exp_v!r}, got {act_v!r}",
                            }
                        )

                status = "PASS" if (not defects and checks_failed == 0) else "FAIL"
                if not defects and checks_failed == 0 and checks_passed == 0:
                    checks_passed = 1
                source_db.finish_sim_verification_run(
                    sim_run_id,
                    status=status,
                    steps_executed=len(recorded_steps),
                    commands_issued=0,
                    checks_passed=checks_passed,
                    checks_failed=checks_failed,
                    actual=final_state,
                    defects=defects,
                )
                return {
                    "sim_run_id": sim_run_id,
                    "mode": "replay",
                    "provenance": "replay",
                    "capture_id": capture_id,
                    "status": status,
                    "steps_executed": len(recorded_steps),
                    "commands_issued": 0,
                    "checks_passed": checks_passed,
                    "checks_failed": checks_failed,
                    "final_state": final_state,
                    "decisions": [s["decision_task"] for s in recorded_steps if s.get("decision_task")],
                    "defects": defects,
                }
            finally:
                brain.db.close()


# ----------------------------------------------------------------------
# 5. Built-in Configurable Scenario Specs & Closed-Loop Simulator
# ----------------------------------------------------------------------
@dataclass
class SimScenarioSpec:
    name: str
    category: str
    description: str
    mode: str = "closed_loop_sim"  # 'replay' | 'closed_loop_sim'
    seed: int = 4242
    max_steps: int = 25
    chaos_mode: bool = False
    allow_death: bool = False
    allow_unknown_lines: int = 0
    runner: Optional[Callable[[BotDatabase, int], dict[str, Any]]] = None


def _build_default_dungeon_world(
    *,
    seed: int = 4242,
    clock: Optional[FakeClock] = None,
    chaos_mode: bool = False,
    initial_char: Optional[dict[str, Any]] = None,
) -> SimulatedMudWorld:
    w = SimulatedMudWorld(seed=seed, clock=clock, chaos_mode=chaos_mode, initial_char=initial_char)
    # 3001: Recall Sanctuary -> north: Town Square 3002, east: Guildhall 3003
    r_altar = SimRoom(
        vnum=3001,
        title="Recall Altar",
        area="Midgaard",
        description="A quiet marble sanctuary stands beneath a vaulted dome.",
        is_no_combat=True,
        exits={
            "north": SimExit("north", 3002),
            "east": SimExit("east", 3003),
        },
        mobs=[
            SimMob(
                name="Gurg, the guild clerk",
                keywords=["gurg", "clerk"],
                level=30,
                hp=900,
                hp_max=900,
                is_npc_clerk=True,
                clerk_phrase="quest",
            )
        ],
    )
    # 3002: Market Square (shopkeeper + open path north to Cavern 3004 + closed/locked east 3005 + blocked chasm west)
    r_square = SimRoom(
        vnum=3002,
        title="Market Square",
        area="Midgaard",
        description="Cobblestones ring with merchants hawking wares.",
        is_no_combat=True,
        exits={
            "south": SimExit("south", 3001),
            "north": SimExit("north", 3004, is_door=True, is_closed=True),
            "east": SimExit("east", 3005, is_door=True, is_closed=True, is_locked=True, key_name="a brass key"),
            "west": SimExit("west", 3099, conditional_message="You need a boat to go there."),
        },
        mobs=[
            SimMob(
                name="Barnaby the Grocer",
                keywords=["barnaby", "grocer", "shopkeeper"],
                level=30,
                hp=900,
                hp_max=900,
                is_shopkeeper=True,
                shop_inventory=[
                    {"name": "a healing potion", "keyword": "potion", "item_type": "potion", "level": 1, "price": 20},
                    {"name": "a loaf of bread", "keyword": "bread", "item_type": "food", "level": 1, "price": 5},
                ],
            )
        ],
    )
    # 3003: Guildhall (trainer)
    r_guild = SimRoom(
        vnum=3003,
        title="Warriors' Guildhall",
        area="Midgaard",
        description="Weapon racks line the oak-paneled hall.",
        is_no_combat=True,
        exits={"west": SimExit("west", 3001)},
        mobs=[
            SimMob(
                name="Master Swordsman",
                keywords=["master", "swordsman", "trainer"],
                level=50,
                hp=1500,
                hp_max=1500,
                is_trainer=True,
            )
        ],
    )
    # 3004: Goblin Cavern
    r_cavern = SimRoom(
        vnum=3004,
        title="Dimly Lit Cavern",
        area="Goblin Caves",
        description="Damp stone walls echo with chittering goblins.",
        exits={
            "south": SimExit("south", 3002),
            "north": SimExit("north", 3006),
        },
        mobs=[
            SimMob(
                name="A cave goblin",
                keywords=["goblin", "cave goblin"],
                level=4,
                hp=45,
                hp_max=45,
                avg_dmg=6,
                max_dmg=10,
                xp_value=140,
                attack_verb="slashes",
                loot_items=["a goblin short sword"],
                gold_coins=15,
            )
        ],
    )
    # 3005: Locked Vault
    r_vault = SimRoom(
        vnum=3005,
        title="Brass Vault",
        area="Midgaard",
        description="A dusty treasury chamber.",
        exits={"west": SimExit("west", 3002)},
        items_on_floor=["a gleaming silver medallion"],
    )
    # 3006: Ogre Lair
    r_lair = SimRoom(
        vnum=3006,
        title="Ogre Lair",
        area="Goblin Caves",
        description="Bones litter the jagged stone floor.",
        exits={"south": SimExit("south", 3004)},
        mobs=[
            SimMob(
                name="An enraged ogre",
                keywords=["ogre", "enraged ogre"],
                level=10,
                hp=260,
                hp_max=260,
                avg_dmg=48,
                max_dmg=75,
                xp_value=450,
                attack_verb="mauls",
                stuns=True,
                is_boss=True,
            )
        ],
    )
    # 2: Limbo / Void
    r_limbo = SimRoom(
        vnum=2,
        title="Limbo",
        area="Limbo",
        description="You float in an endless void.",
        is_limbo=True,
        exits={},
    )
    for rm in (r_altar, r_square, r_guild, r_cavern, r_vault, r_lair, r_limbo):
        w.add_room(rm)
    w.equipped["wield"] = SimItem(
        name="an iron short sword", keyword="sword", item_type="weapon", slot="wield", hitroll=2, damroll=3
    )
    w.equipped["light"] = SimItem(
        name="a brass lantern", keyword="lantern", item_type="light", slot="light"
    )
    w.inventory.append(SimItem(name="a healing potion", keyword="potion", item_type="potion", slot="hold"))
    w.inventory.append(SimItem(name="a loaf of bread", keyword="bread", item_type="food"))
    w.inventory.append(SimItem(name="a leather waterskin", keyword="waterskin", item_type="water"))
    return w


def _make_sandbox_brain(
    tmp_dir: Path,
    *,
    clock: FakeClock,
    seed_cfg_overrides: Optional[dict[str, Any]] = None,
) -> BotBrain:
    ov = dict(seed_cfg_overrides or {})
    cfg = BotConfig(
        db_path=str(tmp_dir / "sim_sandbox.db"),
        env_file=str(tmp_dir / ".env.absent"),
        profiles_path=str(tmp_dir / "profiles.absent.json"),
        credentials_path=str(tmp_dir / "creds.absent.json"),
        non_combat_min_delay=0.0,
        non_combat_max_delay=0.0,
        **ov,
    )
    brain = BotBrain(cfg, clock=clock, wall_clock=clock, simulation_isolated=True)
    brain.login.state = LoginState.LOGGED_IN
    brain.login._logged_in_event.set()
    brain.kill_switch_active = False
    brain.db.set_kv("kill_switch_active", False)
    brain.orchestrator.start("#botstart_sim")
    brain.db.set_kv("recall_room_key", "3001::Recall Altar::Midgaard")
    brain.db.set_kv("recall_choice", "recall")
    # Seed baseline character vitals & skip cold starter bootstrap clutter unless scenario wants it
    brain.db.set_kv("bootstrap_complete", True)
    brain.db.set_kv("prompt_verified", 1)
    return brain


def _seed_world_graph_into_brain(brain: BotBrain, world: SimulatedMudWorld, *, visited_vnums: tuple[int, ...] = (3001, 3002)) -> None:
    room_keys: dict[int, str] = {}
    for vnum, rm in world.rooms.items():
        if vnum == 2:
            continue
        rk = brain.db.upsert_room(
            vnum,
            rm.title,
            rm.area,
            description=rm.description,
            exits_raw=" ".join(sorted(rm.exits.keys())),
            visited=(vnum in visited_vnums),
            mobs_seen=[m.name for m in rm.mobs],
        )
        room_keys[vnum] = rk
        if rm.is_no_combat:
            nc = brain.db.get_kv("no_combat_rooms") or {}
            nc[rk] = {"title": rm.title}
            brain.db.set_kv("no_combat_rooms", nc)
    for vnum, rm in world.rooms.items():
        if vnum == 2 or vnum not in room_keys:
            continue
        for d, ex in rm.exits.items():
            to_rk = room_keys.get(ex.to_vnum)
            brain.db.upsert_room_exit(
                room_keys[vnum],
                d,
                to_room_key=to_rk,
                is_closed=ex.is_closed,
                is_locked=ex.is_locked,
                verified=bool(to_rk and vnum in visited_vnums and ex.to_vnum in visited_vnums and not ex.is_closed and not ex.is_locked and not ex.conditional_message),
            )
    cur_rk = room_keys.get(world.current_vnum, "3001::Recall Altar::Midgaard")
    cur_rm = world.rooms.get(world.current_vnum)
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
        total_copper=world.gold * 100 + world.silver * 10 + world.copper,
        practice_points=world.practices,
        train_points=world.trains,
        alignment=world.alignment,
        position=world.position,
        room_vnum=world.current_vnum,
        room_title=cur_rm.title if cur_rm else "Recall Altar",
        room_area=cur_rm.area if cur_rm else "Midgaard",
        room_key=cur_rk,
        prompt_has_vnum=1,
        prompt_verified=1,
    )
    brain.mapper.current_room_key = cur_rk


async def _run_closed_loop_steps(
    *,
    brain: BotBrain,
    world: SimulatedMudWorld,
    clock: FakeClock,
    max_steps: int,
    stop_when: Callable[[BotBrain, SimulatedMudWorld], bool],
    on_before_step: Optional[Callable[[int, BotBrain, SimulatedMudWorld], None]] = None,
) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for seq in range(1, max_steps + 1):
        assert_simulation_sandbox_isolated(brain)
        if brain.kill_switch_active:
            break
        if on_before_step is not None:
            on_before_step(seq, brain, world)
        pre_s = _compact_state_snapshot(brain.db)
        pre_cmd_idx = len(world.commands_received)
        clock.advance(1.5)
        res = await brain.orchestrator.step_once()
        await asyncio.sleep(0)
        post_s = _compact_state_snapshot(brain.db)
        new_cmds = world.commands_received[pre_cmd_idx:]
        steps.append(
            {
                "seq": seq,
                "sim_ts_sec": clock(),
                "decision_task": res.get("task") or brain.orchestrator.current_task,
                "decision_reason": res.get("reason") or brain.orchestrator.current_reason,
                "attempted_cmd": new_cmds[-1] if new_cmds else None,
                "all_cmds": new_cmds,
                "gate_outcome": "ok" if res.get("executed") else str(res.get("reason") or "skipped"),
                "pre_state": pre_s,
                "post_state": post_s,
            }
        )
        if stop_when(brain, world):
            break
    return steps


def _persist_scenario_result(
    ledger_db: Optional[BotDatabase],
    *,
    scenario_name: str,
    mode: str,
    seed: int,
    steps: list[dict[str, Any]],
    world: Optional[SimulatedMudWorld],
    checks: list[tuple[str, bool, str]],
    defects: list[dict[str, Any]],
    provenance: str = "simulated",
) -> dict[str, Any]:
    passed_cnt = sum(1 for _, ok, _ in checks if ok)
    failed_cnt = sum(1 for _, ok, _ in checks if not ok)
    all_defects = list(defects)
    for cname, ok, msg in checks:
        if not ok:
            all_defects.append({"kind": "failed_recovery", "check": cname, "detail": msg})
    status = "PASS" if (failed_cnt == 0 and len(all_defects) == 0) else "FAIL"
    sim_run_id = f"simrun_{uuid.uuid4().hex[:10]}"
    if ledger_db is not None:
        ledger_db.start_sim_verification_run(
            sim_run_id,
            mode=mode,
            scenario_name=scenario_name,
            seed=seed,
            provenance=provenance,
            expected={c[0]: True for c in checks},
        )
        for st in steps:
            ledger_db.append_sim_verification_step(
                sim_run_id,
                seq=int(st.get("seq") or 0),
                sim_ts_sec=float(st.get("sim_ts_sec") or 0.0),
                decision_task=st.get("decision_task"),
                decision_reason=st.get("decision_reason"),
                attempted_cmd=st.get("attempted_cmd"),
                gate_outcome=st.get("gate_outcome"),
                sim_response=st.get("all_cmds") or [],
                pre_state=st.get("pre_state"),
                post_state=st.get("post_state"),
                commit=False,
            )
        ledger_db.conn.commit()
        ledger_db.finish_sim_verification_run(
            sim_run_id,
            status=status,
            steps_executed=len(steps),
            commands_issued=len(world.commands_received) if world else 0,
            checks_passed=passed_cnt,
            checks_failed=failed_cnt,
            actual={c[0]: ok for c, ok, _ in checks},
            defects=all_defects,
        )
    return {
        "sim_run_id": sim_run_id,
        "scenario": scenario_name,
        "mode": mode,
        "provenance": provenance,
        "seed": seed,
        "status": status,
        "steps_executed": len(steps),
        "commands_issued": len(world.commands_received) if world else 0,
        "checks_passed": passed_cnt,
        "checks_failed": failed_cnt,
        "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in checks],
        "defects": all_defects,
    }


# ----------------------------------------------------------------------
# Individual Scenarios (1-11)
# ----------------------------------------------------------------------
def _scenario_replay_raw_telnet_stream(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 1: Raw RFC854 Telnet bytes + ANSI + wrapped prompt + fused prompt + combat replay."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        tmp_db = BotDatabase(Path(td) / "capture_src.db", wall_clock=clock)
        try:
            # Build raw Telnet stream with IAC WILL ECHO, IAC GA, CRLF, ANSI, wrapped prompt, fused prompt
            raw_chunks: list[bytes] = [
                b"\xff\xfb\x01\xff\xfd\x03\x1b[1;32mScore for Loriska\x1b[0m\r\n",
                b"Name: Loriska        Class: Vampire      Race: Vampire\r\n",
                b"Level: 7             Alignment: -700      Armor Class: -30\r\n",
                b"Hitpoints: 210/210   Blood Points: 55/60   Mana: 110/110   Movement: 160/160\r\n",
                b"Practices: 4   Trains: 2   Gold: 45   Silver: 10   Copper: 20   Total Copper: 4620\r\n",
                b"[Exits: north south]\r\n",
                b"     A cave goblin is here.\r\n",
                b"[BOT|210/210hp 55/60bp 110/110mana 160/160mv -700 1400/3200 day Room:3004]>\xff\xf9",
                b"Your slash EVISCERATES A cave goblin!\r\n",
                b"A cave goblin's blow slashes you for 12 damage!\r\n",
                # Wrapped 80-col prompt
                b"<BOTF|198/210hp 55/60bp 110/110mana 160/160mv -700 1400/3200 day Room:3004\r\n",
                b"Opp:has quite a few wounds>\r\n",
                # Fused prompt followed immediately by kill & XP
                b"A cave goblin is DEAD!!\r\n",
                b"You receive 180 experience points.\r\n",
                b"<BOTF|198/210hp 55/60bp 110/110mana 160/160mv -700 1580/3200 day Room:3004>You feel energized.\r\n",
                b"[BOT|198/210hp 55/60bp 110/110mana 160/160mv -700 1580/3200 day Room:3004]>\r\n",
            ]
            cap_id = import_raw_telnet_transcript(
                tmp_db,
                raw_chunks,
                label="replay_raw_telnet_stream",
                source="raw_bytes",
                provenance="captured_raw",
            )
            res = ReplayRunner.replay_capture(
                tmp_db,
                cap_id,
                expected={
                    "char_name": "Loriska",
                    "class_name": "Vampire",
                    "level": 7,
                    "hp_cur": 198,
                    "hp_max": 210,
                    "room_vnum": 3004,
                    "xp_cur": 1580,
                },
                allow_unknown_lines=1,  # e.g. 'You feel energized.' flavor text
            )
            if ledger_db is not None and ledger_db is not tmp_db:
                # Copy run summary into caller ledger DB cleanly
                ledger_db.start_sim_verification_run(
                    res["sim_run_id"],
                    mode="replay",
                    scenario_name="replay_raw_telnet_stream",
                    capture_id=cap_id,
                    provenance="replay",
                    expected={"char_name": "Loriska", "level": 7, "hp_cur": 198},
                )
                ledger_db.finish_sim_verification_run(
                    res["sim_run_id"],
                    status=res["status"],
                    steps_executed=res["steps_executed"],
                    commands_issued=0,
                    checks_passed=res["checks_passed"],
                    checks_failed=res["checks_failed"],
                    actual=res["final_state"],
                    defects=res["defects"],
                )
            return {
                "scenario": "replay_raw_telnet_stream",
                "mode": "replay",
                "provenance": "replay",
                "status": res["status"],
                "steps_executed": res["steps_executed"],
                "commands_issued": 0,
                "checks_passed": res["checks_passed"],
                "checks_failed": res["checks_failed"],
                "defects": res["defects"],
                "decisions": res["decisions"],
            }
        finally:
            tmp_db.close()


def _scenario_combat_win_and_damage_verbs(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 2: Closed-loop hunting, damage-verb learning, corpse loot & XP progression."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(
            seed=seed,
            clock=clock,
            initial_char={"room_vnum": 3004, "hp": 180, "hp_max": 180, "xp": 1200},
        )
        brain = _make_sandbox_brain(Path(td), clock=clock)
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 3002, 3004))
            brain.db.set_kv("active_hunt_target", "A cave goblin")
            brain.db.set_kv("active_hunt_keyword", "goblin")
            # Ensure goblin room has verified mob entry
            brain.db.record_mob_spawn("A cave goblin", "3004::Dimly Lit Cavern::Goblin Caves", 3004, "Goblin Caves")

            async def _run() -> list[dict[str, Any]]:
                return await _run_closed_loop_steps(
                    brain=brain,
                    world=world,
                    clock=clock,
                    max_steps=12,
                    stop_when=lambda b, w: w.xp >= 1340 and w.fighting_mob is None,
                )

            steps = asyncio.run(_run())
            dv_cnt = int(
                (brain.db.conn.execute("SELECT COUNT(*) AS c FROM damage_verb_observations").fetchone() or {"c": 0})["c"]
            )
            enc_rows = brain.db.get_mob_encounters("A cave goblin", limit=5)
            checks = [
                ("goblin_killed_xp_gained", world.xp >= 1340, f"xp={world.xp}"),
                ("damage_verbs_recorded", dv_cnt >= 1, f"dv_cnt={dv_cnt}"),
                ("encounter_victory_logged", any(r.get("outcome") == "victory" for r in enc_rows), f"enc={enc_rows}"),
                ("all_cmds_via_gate", len(world.commands_received) <= brain.gate.transmit_count, "gate checked"),
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=steps, world=world, allow_unknown_lines=1)
            return _persist_scenario_result(
                ledger_db,
                scenario_name="combat_win_and_damage_verbs",
                mode="closed_loop_sim",
                seed=seed,
                steps=steps,
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


def _scenario_combat_burst_stun_and_flee(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 3: Heavy burst + stun hold + safe flee via CombatEngine."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(
            seed=seed,
            clock=clock,
            initial_char={"room_vnum": 3006, "hp": 120, "hp_max": 200, "bp": 40, "bp_max": 50},
        )
        world.rooms[3006].mobs[0].avg_dmg = 40
        import dataclasses as _dc
        brain = _make_sandbox_brain(Path(td), clock=clock)
        brain.combat.config = _dc.replace(brain.combat.config, flee_hp_pct=0.45)
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 3002, 3004, 3006))
            # Start active fight with the stunning heavy-hitter ogre
            ogre = world.rooms[3006].mobs[0]
            world.fighting_mob = ogre
            world.position = "fighting"
            brain.db.update_character_vitals(in_combat=1, position="fighting", opponent_condition="is in excellent condition.")
            brain.combat._ensure_fight(ogre.name, target_kw="ogre")

            async def _run() -> list[dict[str, Any]]:
                # First round: ogre stuns player -> retry after stun wears off -> flee to safety
                return await _run_closed_loop_steps(
                    brain=brain,
                    world=world,
                    clock=clock,
                    max_steps=12,
                    stop_when=lambda b, w: w.fighting_mob is None and w.current_vnum != 3006,
                )

            steps = asyncio.run(_run())
            fled_cleanly = (world.fighting_mob is None) and (world.current_vnum != 3006)
            checks = [
                ("fled_from_ogre_lair", fled_cleanly, f"vnum={world.current_vnum}, fighting={world.fighting_mob}"),
                ("survived_burst", world.death_count == 0 and world.hp > 0, f"hp={world.hp}, deaths={world.death_count}"),
                ("flee_command_issued", any("flee" in (st.get("all_cmds") or []) for st in steps), f"cmds={world.commands_received}"),
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=steps, world=world, allow_unknown_lines=1)
            return _persist_scenario_result(
                ledger_db,
                scenario_name="combat_burst_stun_and_flee",
                mode="closed_loop_sim",
                seed=seed,
                steps=steps,
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


def _scenario_survival_healing_hunger_thirst_light_bp(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 4: Hunger, thirst, light-out spare lantern, low HP heal & low BP recovery."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(
            seed=seed,
            clock=clock,
            initial_char={"room_vnum": 3001, "hp": 80, "hp_max": 200, "bp": 40, "bp_max": 50},
        )
        # Drop equipped light, place spare torch in inventory
        world.equipped.pop("light", None)
        world.inventory.append(SimItem(name="a bright torch", keyword="torch", item_type="light", slot="light"))
        world.hungry_ticks = 2
        world.thirsty_ticks = 2
        brain = _make_sandbox_brain(Path(td), clock=clock)
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 3002))
            brain.db.upsert_consumable(item_key="a loaf of bread", item_name="a loaf of bread", keyword="bread", item_type="food", role="food", count=1, identified=True)
            brain.db.upsert_consumable(item_key="a leather waterskin", item_name="a leather waterskin", keyword="waterskin", item_type="water", role="water", count=1, identified=True)
            brain.db.upsert_consumable(item_key="a healing potion", item_name="a healing potion", keyword="potion", item_type="potion", role="healing", effects=["heal"], count=1, identified=True)
            brain.db.upsert_consumable(item_key="a bright torch", item_name="a bright torch", keyword="torch", item_type="light", role="light", count=1, identified=True)
            brain.combat.hunger_pending = True
            brain.combat.thirst_pending = True
            brain.db.set_kv("light_needed", True)
            brain.db.set_kv("light_out_pending", True)

            async def _run() -> list[dict[str, Any]]:
                return await _run_closed_loop_steps(
                    brain=brain,
                    world=world,
                    clock=clock,
                    max_steps=10,
                    stop_when=lambda b, w: (
                        not b.combat.hunger_pending
                        and not b.combat.thirst_pending
                        and "light" in w.equipped
                        and w.hp >= 150
                    ),
                )

            steps = asyncio.run(_run())
            checks = [
                ("hunger_resolved", not brain.combat.hunger_pending and world.hungry_ticks == 0, f"hunger={brain.combat.hunger_pending}"),
                ("thirst_resolved", not brain.combat.thirst_pending and world.thirsty_ticks == 0, f"thirst={brain.combat.thirst_pending}"),
                ("spare_light_equipped", "light" in world.equipped, f"equipped={list(world.equipped.keys())}"),
                ("hp_recovered", world.hp >= 150, f"hp={world.hp}/{world.hp_max}"),
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=steps, world=world, allow_unknown_lines=2)
            return _persist_scenario_result(
                ledger_db,
                scenario_name="survival_healing_hunger_thirst_light_bp",
                mode="closed_loop_sim",
                seed=seed,
                steps=steps,
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


def _scenario_death_corpse_recovery_and_avoidance(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 5: Player dies in Ogre Lair -> respawn at Recall -> corpse recovery & danger quarantine."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(
            seed=seed,
            clock=clock,
            initial_char={"room_vnum": 3006, "hp": 15, "hp_max": 180},
        )
        # Clear ogre so corpse retrieval path back to 3006 succeeds once safe, testing recovery path
        brain = _make_sandbox_brain(Path(td), clock=clock)
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 3002, 3004, 3006))
            # Simulate incoming lethal blow from An enraged ogre
            ogre = world.rooms[3006].mobs[0]
            world.fighting_mob = ogre
            brain.combat._ensure_fight(ogre.name, target_kw="ogre")
            # Deliver real server lines for death
            death_lines = world._execute_mob_counterattack(ogre)
            # Clear ogre now so recovery path in sim succeeds after quarantine/timer test, while recording death room
            world.rooms[3006].mobs.clear()
            # Re-open closed door on 3002->3004 for direct return path
            world.rooms[3002].exits["north"].is_closed = False
            brain.db.upsert_room_exit("3002::Market Square::Midgaard", "north", to_room_key="3004::Dimly Lit Cavern::Goblin Caves", is_closed=False, verified=True)
            for dl in death_lines:
                brain.on_incoming_line(dl, strip_ansi(dl), is_prompt_hint=False)
            p_line = world.format_prompt()
            brain.on_incoming_line(p_line, p_line, is_prompt_hint=True)

            # Verify death safely engaged kill-switch AND armed corpse_recovery timer, then simulate #botstart resume
            halted_on_death = bool(brain.kill_switch_active)
            corpse_kv = brain.db.get_kv("corpse_recovery")
            brain.kill_switch_active = False
            brain.db.set_kv("kill_switch_active", False)
            brain.orchestrator.start("#botstart_sim")
            async def _run() -> list[dict[str, Any]]:
                return await _run_closed_loop_steps(
                    brain=brain,
                    world=world,
                    clock=clock,
                    max_steps=8,
                    stop_when=lambda b, w: w.corpse_vnum is None and not ((b.db.get_kv("corpse_recovery") or {}).get("active")),
                )

            steps = asyncio.run(_run())
            checks = [
                ("death_engaged_safety_halt", halted_on_death, f"halted_on_death={halted_on_death}"),
                ("death_armed_corpse_timer", bool(corpse_kv and corpse_kv.get("active")), f"corpse_kv={corpse_kv}"),
                ("corpse_recovered_in_world", world.corpse_vnum is None and len(world.corpse_items) == 0, f"corpse_vnum={world.corpse_vnum}"),
                ("planner_prioritized_corpse", any(st.get("decision_task") == "corpse_recovery" for st in steps), f"tasks={[s.get('decision_task') for s in steps]}"),
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(
                brain=brain, steps=steps, world=world, allow_death=True, allow_unknown_lines=2
            )
            return _persist_scenario_result(
                ledger_db,
                scenario_name="death_corpse_recovery_and_avoidance",
                mode="closed_loop_sim",
                seed=seed,
                steps=steps,
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


def _scenario_blocked_locked_conditional_exits_and_gate(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 6: Closed door open, locked door unlock+open with key, permanent block + CommandGate repeat guard."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(seed=seed, clock=clock, initial_char={"room_vnum": 3002})
        world.inventory.append(SimItem(name="a brass key", keyword="key", item_type="key"))
        brain = _make_sandbox_brain(Path(td), clock=clock)
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 3002))

            async def _run() -> dict[str, Any]:
                # 1. Closed north door -> _handle_door opens it, step_move enters 3004, then return south to 3002
                sq_key = "3002::Market Square::Midgaard"
                ex_north = next(e for e in brain.db.get_room_exits(sq_key) if e["direction"] == "north")
                opened_n = await brain.mapper._handle_door(sq_key, ex_north, ["a brass key"])
                ok_n, rk_n = await brain.mapper.step_move("north")
                if ok_n:
                    await brain.mapper.step_move("south")
                # 2. Locked east door -> find_and_open_locked_door_with_key unlocks + opens, step_move enters 3005, then return west
                unlock_res = await brain.mapper.find_and_open_locked_door_with_key(
                    key_name="a brass key",
                    area="Midgaard",
                )
                ok_e, rk_e = await brain.mapper.step_move("east")
                if ok_e:
                    await brain.mapper.step_move("west")
                # 3. Conditional boat exit west from 3002 -> marked blocked, never looped
                ok_w, _ = await brain.mapper.step_move("west")
                # 4. CommandGate repeat guard: send 3 identical valid non-combat commands in 30s window -> 4th blocked!
                await brain.gate.send("score", cooldown_key="sim:rep:1", respect_cooldown=False)
                await brain.gate.send("score", cooldown_key="sim:rep:2", respect_cooldown=False)
                await brain.gate.send("score", cooldown_key="sim:rep:3", respect_cooldown=False)
                repeat_blocked = False
                try:
                    await brain.gate.send("score", cooldown_key="sim:rep:4", respect_cooldown=False)
                except FailedActionError:
                    repeat_blocked = True
                return {
                    "opened_n": opened_n,
                    "ok_n": ok_n,
                    "rk_n": rk_n,
                    "unlock_res": unlock_res,
                    "ok_e": ok_e,
                    "rk_e": rk_e,
                    "ok_w": ok_w,
                    "repeat_blocked": repeat_blocked,
                }

            out = asyncio.run(_run())
            west_ex = next(
                (e for e in brain.db.get_room_exits("3002::Market Square::Midgaard") if e["direction"] == "west"),
                None,
            )
            checks = [
                ("closed_door_opened_and_traversed", bool(out["ok_n"]) and "3004::" in str(out["rk_n"]), f"out={out}"),
                ("locked_door_unlocked_with_key", bool(out["ok_e"]) and "3005::" in str(out["rk_e"]), f"out={out}"),
                ("conditional_boat_exit_blocked", (not out["ok_w"]) and bool(west_ex and west_ex.get("blocked_reason")), f"west_ex={west_ex}"),
                ("command_gate_repeat_guard_enforced", bool(out["repeat_blocked"]), f"repeat_blocked={out['repeat_blocked']}"),
            ]
            steps = [
                {
                    "seq": 1,
                    "sim_ts_sec": clock(),
                    "decision_task": "travel",
                    "decision_reason": "blocked_locked_conditional_exits",
                    "attempted_cmd": world.commands_received[-1] if world.commands_received else None,
                    "gate_outcome": "ok",
                    "all_cmds": list(world.commands_received),
                    "pre_state": {},
                    "post_state": _compact_state_snapshot(brain.db),
                }
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=steps, world=world, allow_unknown_lines=1)
            return _persist_scenario_result(
                ledger_db,
                scenario_name="blocked_locked_conditional_exits_and_gate",
                mode="closed_loop_sim",
                seed=seed,
                steps=steps,
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


def _scenario_equipment_upgrade_and_weight_bags(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 7: Identify upgrade blade, equip over weaker sword, and stow excess items into bag."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(seed=seed, clock=clock, initial_char={"room_vnum": 3001})
        strong_sword = SimItem(
            name="a gleaming steel blade",
            keyword="blade",
            item_type="weapon",
            slot="wield",
            level=5,
            hitroll=5,
            damroll=7,
            identified=False,
            price_copper=500,
        )
        bag = SimItem(name="a sturdy leather backpack", keyword="backpack", item_type="bag", slot="about")
        world.inventory.append(strong_sword)
        world.inventory.append(bag)
        spare_items = [
            ("a bronze ring", "ring", "finger"),
            ("a silver bracelet", "bracelet", "wrist"),
            ("an obsidian amulet", "amulet", "neck"),
            ("a studded belt", "belt", "waist"),
            ("a pair of gauntlets", "gauntlets", "hands"),
            ("a pair of leather boots", "boots", "feet"),
            ("an iron helm", "helm", "head"),
            ("a woolen cloak", "cloak", "about"),
            ("a pair of greaves", "greaves", "legs"),
            ("a brass bracer", "bracer", "arms"),
            ("a tarnished circlet", "circlet", "head"),
            ("a silk sash", "sash", "waist"),
            ("a travel mantle", "mantle", "about"),
            ("an oak buckler", "buckler", "shield"),
            ("a carved mask", "mask", "face"),
        ]
        for s_name, s_kw, s_slot in spare_items:
            world.inventory.append(SimItem(name=s_name, keyword=s_kw, item_type="armor", slot=s_slot, hitroll=1))
        brain = _make_sandbox_brain(Path(td), clock=clock)
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001,))
            for s_name, s_kw, s_slot in spare_items:
                brain.db.upsert_item(
                    s_name,
                    s_kw,
                    item_type="armor",
                    wear_location=s_slot,
                    stats=[("Affects hitroll", "1")],
                )
            # Seed baseline equipped weaker sword in DB, identify spell, and flag unidentified blade
            brain.db.upsert_equipped_gear(
                slot="wield",
                item_key="an iron short sword",
                item_name="an iron short sword",
                keyword="sword",
                score=15.0,
            )
            brain.db.upsert_character_skill(
                char_name=world.char_name,
                class_name=world.class_name,
                skill_type="spell",
                skill_name="identify",
                unlocked_level=1,
                current_pct=75,
                adept_pct=75,
                category="spell",
            )
            brain.db.set_kv("unidentified_items_flagged", ["a gleaming steel blade"])
            brain.db.update_character_vitals(inventory_count=len(world.inventory))

            async def _run() -> dict[str, Any]:
                # 1. Identify + score + equip upgrade via EquipmentManager
                id_res = await brain.equipment.identify_item("blade", item_name_hint="a gleaming steel blade")
                eq_res = await brain.equipment.equip_if_upgrade("blade", id_res.get("item_key") or "a gleaming steel blade")
                # 2. Stow excess baggable items into backpack via manage_carry_and_weight (fetches paginated inventory via CommandGate)
                carry_res = await brain.equipment.manage_carry_and_weight(
                    mapper=brain.mapper,
                    carry_trigger_threshold=15,
                )
                return {"id_res": id_res, "eq_res": eq_res, "carry_res": carry_res}

            out = asyncio.run(_run())
            wielded = world.equipped.get("wield")
            checks = [
                ("item_identified", bool(strong_sword.identified), f"id_res={out['id_res']}"),
                ("upgrade_sword_equipped", wielded is not None and wielded.keyword == "blade", f"wielded={wielded.name if wielded else None}"),
                ("bag_stowed_items", len(bag.contents) >= 1 or len(world.inventory) < 19, f"bag_contents={len(bag.contents)}, inv={len(world.inventory)}"),
            ]
            steps = [
                {
                    "seq": 1,
                    "sim_ts_sec": clock(),
                    "decision_task": "equipment",
                    "decision_reason": "identify_equip_and_bag_stow",
                    "attempted_cmd": world.commands_received[-1] if world.commands_received else None,
                    "gate_outcome": "ok",
                    "all_cmds": list(world.commands_received),
                    "pre_state": {},
                    "post_state": _compact_state_snapshot(brain.db),
                }
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=steps, world=world, allow_unknown_lines=2)
            return _persist_scenario_result(
                ledger_db,
                scenario_name="equipment_upgrade_and_weight_bags",
                mode="closed_loop_sim",
                seed=seed,
                steps=steps,
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


def _scenario_npc_tells_merchants_shops_currency(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 8: Merchant exclusion, shop list/buy currency deduction, NPC tell allow vs player tell #botstop."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(seed=seed, clock=clock, initial_char={"room_vnum": 3002, "gold": 50})
        brain = _make_sandbox_brain(Path(td), clock=clock)
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 3002))

            # 1. Verify merchant is excluded from hunt targets
            excl_merchant, _ = brain.hunting.is_excluded_mob("Barnaby the Grocer", brain.db.get_character_state(), room_key="3002::Market Square::Midgaard")
            # 2. NPC tell from Gurg must NOT halt bot
            brain.on_incoming_line("Gurg tells you 'Seek the goblin cavern north!'", "Gurg tells you 'Seek the goblin cavern north!'")
            stopped_on_npc_tell = brain.kill_switch_active

            # 3. Shop list + buy potion deducts currency
            async def _shop() -> dict[str, Any]:
                for t in ("read", "recite", "quaff", "drop"):
                    brain.db.upsert_help_topic(t, 1, [t], t, body_plain=f"Help on {t}: use {t} <item>.")
                shop_res = await brain.supplies.verify_shop_consumables(
                    "Barnaby the Grocer",
                    room_key="3002::Market Square::Midgaard",
                )
                await brain.gate.send("buy potion", cooldown_key="sim:shop:buy", respect_cooldown=False)
                return shop_res

            asyncio.run(_shop())
            cmds_before_stop = len(world.commands_received)

            # 4. Private player tell from unknown player MUST halt bot immediately via #botstop
            brain.on_incoming_line("StrangerPlayer tells you 'Are you a bot?'", "StrangerPlayer tells you 'Are you a bot?'")
            stopped_on_player_tell = brain.kill_switch_active

            # Ensure kill_switch prevents any further gate sends
            blocked_after_stop = False
            try:
                res_after = asyncio.run(brain.gate.send("look", cooldown_key="sim:after_stop", respect_cooldown=False))
                blocked_after_stop = (res_after.outcome != "ok") and (len(world.commands_received) == cmds_before_stop)
            except Exception:
                blocked_after_stop = (len(world.commands_received) == cmds_before_stop)

            checks = [
                ("merchant_excluded_from_combat", bool(excl_merchant), f"excl={excl_merchant}"),
                ("npc_tell_did_not_halt", not stopped_on_npc_tell, f"stopped_on_npc_tell={stopped_on_npc_tell}"),
                ("shop_buy_deducted_gold", world.gold == 30, f"gold={world.gold}"),
                ("player_tell_engaged_botstop", bool(stopped_on_player_tell), f"ks={stopped_on_player_tell}"),
                ("no_cmd_sent_after_botstop", len(world.commands_received) == cmds_before_stop and blocked_after_stop, f"cmds={world.commands_received}"),
            ]
            steps = [
                {
                    "seq": 1,
                    "sim_ts_sec": clock(),
                    "decision_task": "npc_and_shop",
                    "decision_reason": "tell_guard_and_shop",
                    "attempted_cmd": world.commands_received[-1] if world.commands_received else None,
                    "gate_outcome": "stopped" if stopped_on_player_tell else "ok",
                    "all_cmds": list(world.commands_received),
                    "pre_state": {},
                    "post_state": _compact_state_snapshot(brain.db),
                }
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=steps, world=world, allow_unknown_lines=2)
            return _persist_scenario_result(
                ledger_db,
                scenario_name="npc_tells_merchants_shops_currency",
                mode="closed_loop_sim",
                seed=seed,
                steps=steps,
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


def _scenario_quests_and_skills_training(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 9: Practice skills at trainer, respect trainer cap, and accept clerk quest."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(
            seed=seed,
            clock=clock,
            initial_char={"room_vnum": 3003, "class_name": "Warrior", "level": 6, "practices": 2, "trains": 0},
        )
        world.active_skills["enhanced damage"] = 40
        world.active_skills["bash"] = 75  # at trainer cap
        brain = _make_sandbox_brain(Path(td), clock=clock, seed_cfg_overrides={"quest_priority_min_level": 5})
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 3002, 3003))
            brain.db.upsert_help_topic("practice", 1, ["prac"], "practice", body_plain="Syntax: practice [skill]. Visit your guildmaster to practice.")
            brain.db.upsert_help_topic("warrior", 1, ["warriors"], "warrior", body_plain="Warriors train in the Warriors' Guildhall with the Master Swordsman.")
            brain.db.upsert_character_skill(
                char_name=world.char_name,
                class_name=world.class_name,
                skill_type="skill",
                skill_name="enhanced damage",
                unlocked_level=1,
                current_pct=40,
                adept_pct=75,
                category="skill",
            )
            brain.db.upsert_character_skill(
                char_name=world.char_name,
                class_name=world.class_name,
                skill_type="skill",
                skill_name="bash",
                unlocked_level=1,
                current_pct=75,
                adept_pct=75,
                category="skill",
            )
            brain.db.upsert_quest_giver(
                room_key="3001::Recall Altar::Midgaard",
                mob_name="Gurg, the guild clerk",
                area="Midgaard",
                trigger_text="Gurg, the guild clerk asks you 'Will you say quest to help me?'",
                requested_phrase="quest",
            )

            async def _run() -> list[dict[str, Any]]:
                # Step 1-2: train skill at guildhall, then travel to clerk & accept quest
                steps = await _run_closed_loop_steps(
                    brain=brain,
                    world=world,
                    clock=clock,
                    max_steps=10,
                    stop_when=lambda b, w: w.practices <= 0 and w.active_quest is not None,
                )
                return steps

            steps = asyncio.run(_run())
            checks = [
                ("skill_practiced_upward", world.active_skills["enhanced damage"] > 40, f"pct={world.active_skills['enhanced damage']}"),
                ("quest_accepted_from_clerk", world.active_quest is not None, f"quest={world.active_quest}"),
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=steps, world=world, allow_unknown_lines=4)
            return _persist_scenario_result(
                ledger_db,
                scenario_name="quests_and_skills_training",
                mode="closed_loop_sim",
                seed=seed,
                steps=steps,
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


def _scenario_limbo_hallucination_pager_disconnect(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 10: Limbo #2 escape, hallucination freeze, multi-page pager advance, and disconnect recovery."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(seed=seed, clock=clock, initial_char={"room_vnum": 2, "mental_state": 30})
        world.learned_help_lines["combat"] = [f"Combat help line #{i}" for i in range(1, 16)]
        brain = _make_sandbox_brain(Path(td), clock=clock)
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 3002))
            brain.db.mark_room_quest_hub("3001::Recall Altar::Midgaard", True)
            brain.db.update_character_vitals(room_vnum=2, room_title="Limbo", room_area="Limbo", room_key="2::Limbo::Limbo", mental_state=30)
            brain.on_incoming_line("You are hallucinating!", "You are hallucinating!")

            async def _run() -> dict[str, Any]:
                # 1. Orchestrator step escapes Limbo #2 -> Recall Altar #3001 & tends mind
                steps = await _run_closed_loop_steps(
                    brain=brain,
                    world=world,
                    clock=clock,
                    max_steps=4,
                    stop_when=lambda b, w: w.current_vnum == 3001 and w.mental_state == 0,
                )
                # 2. Multi-page pager test
                help_res = await brain.gate.send("help combat", cooldown_key="sim:pager", respect_cooldown=False)
                # 3. Disconnect & Reconnect event handling
                brain.login.on_mud_disconnected("unexpected_disconnect")
                disc_state = brain.login.state.value
                brain.login.on_mud_reconnected()
                brain.login.state = LoginState.LOGGED_IN
                brain.login._logged_in_event.set()
                return {"steps": steps, "help_lines": len(help_res.lines), "disc_state": disc_state}

            out = asyncio.run(_run())
            checks = [
                ("escaped_limbo_to_recall", world.current_vnum == 3001, f"vnum={world.current_vnum}"),
                ("tended_mind_cleared_halluc", world.mental_state == 0, f"mental={world.mental_state}"),
                ("pager_collected_all_pages", out["help_lines"] >= 14, f"help_lines={out['help_lines']}"),
                ("disconnect_state_tracked", out["disc_state"] in ("DISCONNECTED", "RECONNECTING"), f"state={out['disc_state']}"),
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=out["steps"], world=world, allow_unknown_lines=2)
            return _persist_scenario_result(
                ledger_db,
                scenario_name="limbo_hallucination_pager_and_disconnect",
                mode="closed_loop_sim",
                seed=seed,
                steps=out["steps"],
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


def _scenario_seeded_chaos_endurance(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 11: Seeded PRNG simulation verifying determinism & loop freedom under perturbations."""
    def _run_once(run_seed: int) -> tuple[dict[str, Any], SimulatedMudWorld, list[dict[str, Any]], list[dict[str, Any]]]:
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as td:
            world = _build_default_dungeon_world(
                seed=run_seed,
                clock=clock,
                chaos_mode=True,
                initial_char={"room_vnum": 3004, "hp": 190, "hp_max": 190, "xp": 1200},
            )
            world.rooms[3004].mobs.append(
                SimMob(name="A cave goblin", keywords=["goblin"], level=4, hp=45, hp_max=45, avg_dmg=6, max_dmg=10, xp_value=140)
            )
            brain = _make_sandbox_brain(Path(td), clock=clock)
            try:
                world.bind_brain(brain)
                _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 3002, 3004))
                brain.db.set_kv("active_hunt_target", "A cave goblin")
                brain.db.set_kv("active_hunt_keyword", "goblin")
                brain.db.record_mob_spawn("A cave goblin", "3004::Dimly Lit Cavern::Goblin Caves", 3004, "Goblin Caves")
                brain.db.upsert_consumable(item_key="a healing potion", item_name="a healing potion", keyword="potion", item_type="potion", role="healing", effects=["heal"], count=1, identified=True)
                brain.db.upsert_consumable(item_key="a loaf of bread", item_name="a loaf of bread", keyword="bread", item_type="food", role="food", count=1, identified=True)

                def _inject(seq: int, b: BotBrain, w: SimulatedMudWorld) -> None:
                    if seq == 2:
                        b.on_incoming_line("You are a mite peckish.", "You are a mite peckish.")

                steps = asyncio.run(
                    _run_closed_loop_steps(
                        brain=brain,
                        world=world,
                        clock=clock,
                        max_steps=16,
                        stop_when=lambda b, w: w.xp >= 1480 and not b.combat.hunger_pending,
                        on_before_step=_inject,
                    )
                )
                anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=steps, world=world, allow_unknown_lines=2)
                snap = {
                    "xp": world.xp,
                    "hp": world.hp,
                    "cmds": list(world.commands_received),
                    "deaths": world.death_count,
                }
                return snap, world, steps, anoms
            finally:
                brain.db.close()

    snap1, world1, steps1, anoms1 = _run_once(seed)
    snap2, _, _, _ = _run_once(seed)
    deterministic_match = (snap1["xp"] == snap2["xp"] and snap1["cmds"] == snap2["cmds"])
    checks = [
        ("deterministic_seeded_repeat", deterministic_match, f"run1_cmds={len(snap1['cmds'])}, run2_cmds={len(snap2['cmds'])}"),
        ("chaos_combat_progress", snap1["xp"] > 1200, f"xp={snap1['xp']}"),
        ("no_unexpected_deaths", snap1["deaths"] == 0, f"deaths={snap1['deaths']}"),
    ]
    return _persist_scenario_result(
        ledger_db,
        scenario_name="seeded_chaos_endurance",
        mode="closed_loop_sim",
        seed=seed,
        steps=steps1,
        world=world1,
        checks=checks,
        defects=anoms1,
    )


def _scenario_loriska_kzi_cleric_recovery(ledger_db: Optional[BotDatabase], seed: int) -> dict[str, Any]:
    """Scenario 12: Offline replay of kzi.txt Lv5 Cleric (expired corpse timer, bare recall menu, Cleric heals, create food + full pack stow)."""
    clock = FakeClock()
    with tempfile.TemporaryDirectory() as td:
        world = _build_default_dungeon_world(
            seed=seed,
            clock=clock,
            initial_char={
                "char_name": "Loriska",
                "race": "Drow",
                "class_name": "Cleric",
                "level": 5,
                "hp": 64,
                "hp_max": 64,
                "mana": 146,
                "mana_max": 146,
                "mv": 240,
                "mv_max": 240,
                "xp": 49237,
                "xp_needed": 44513,
                "alignment": -1000,
                "practices": 0,
                "trains": 0,
                "room_vnum": 1730,
                "recall_menu_only": True,
                "inventory_max": 5,
                "dod_affect_none_msg": True,
                "skills": {
                    "cure light": 21,
                    "cure serious": 19,
                    "create food": 29,
                    "create water": 19,
                    "bless": 21,
                    "faerie fire": 24,
                },
            },
        )
        world.add_room(
            SimRoom(
                vnum=1730,
                title="Magical Room",
                area="Hobgoblin Keep",
                description="This small room appears to be a simple man-made cave.",
                exits={"northeast": SimExit("northeast", 3001)},
            )
        )
        world.rooms[3001].exits["southwest"] = SimExit("southwest", 1730)
        world.inventory = [
            SimItem(name="a sturdy leather backpack", keyword="backpack", item_type="bag", slot="about"),
            SimItem(name="a wooden buckler", keyword="buckler", item_type="armor", slot="shield"),
            SimItem(name="an orc's ring", keyword="ring", item_type="armor", slot="finger"),
            SimItem(name="an iron bracer", keyword="bracer", item_type="armor", slot="wrist"),
            SimItem(name="a leather waterskin", keyword="waterskin", item_type="water"),
        ]
        brain = _make_sandbox_brain(Path(td), clock=clock)
        try:
            world.bind_brain(brain)
            _seed_world_graph_into_brain(brain, world, visited_vnums=(3001, 1730))
            brain.db.update_character_vitals(
                char_name="Loriska",
                race="Drow",
                class_name="Cleric",
                level=5,
                hp_cur=64,
                hp_max=64,
                resource_cur=146,
                resource_max=146,
                resource_type="mana",
                mv_cur=240,
                mv_max=240,
                room_vnum=1730,
                room_title="Magical Room",
                room_area="Hobgoblin Keep",
                room_key="1730::Magical Room::Hobgoblin Keep",
                inventory_count=5,
            )
            for sp_name, pct, ulvl in (
                ("cure light", 21, 1),
                ("cure serious", 19, 5),
                ("create food", 29, 3),
                ("create water", 19, 2),
                ("bless", 21, 5),
            ):
                brain.db.upsert_character_skill(
                    char_name="Loriska",
                    class_name="Cleric",
                    skill_type="spell",
                    skill_name=sp_name,
                    unlocked_level=ulvl,
                    current_pct=pct,
                    adept_pct=75,
                    category="spell",
                )
            brain.db.set_kv(
                "corpse_recovery",
                {
                    "active": True,
                    "room_vnum": 1730,
                    "room_key": "1730::Magical Room::Hobgoblin Keep",
                    "expires_at": clock() - 1.0,
                    "death_at": clock() - 901.0,
                },
            )
            lack_initial, ok_initial, _summary_initial = brain.orchestrator._compute_needs(brain.db.get_character_state())

            async def _run() -> dict[str, Any]:
                # 1. Step 1 handles expired corpse recovery cleanly (clears timer, records failure, triggers regear)
                steps = await _run_closed_loop_steps(
                    brain=brain,
                    world=world,
                    clock=clock,
                    max_steps=2,
                    stop_when=lambda b, w: False,
                )
                # 2. Bare recall must NOT count as recall; learns plain_recall_sets_point_only
                recall_res = await brain.survival.attempt_recall_escape(
                    mapper=brain.mapper,
                    skip_if_at_hub=False,
                )
                # 3. Cast create food with (Magical) prefix & full pack -> stows item -> gets fig -> eats fig
                brain.combat.hunger_pending = True
                food_res = await brain.survival.satisfy_hunger(
                    mapper=brain.mapper,
                    allow_remote_resupply=False,
                )
                # 4. StreamParser verification on genuine kzi.txt + 2026-12-20#23-05-18.txt lines
                sample_lines = [
                    "<383/383 276/276m 380mv 11730738/1579262 -1000 > [day]",
                    "No cantrip or skill affects you.",
                    "Possible recall locations:",
                    "  1 -- Hilorex",
                    "Recall point set to: Hilorex",
                    "The sun sets in the west.",
                    "No help on that word.",
                    "Config which option?",
                    "Your body is moving at a normal rate.",
                    "You feel great.",
                ]
                unknowns = [
                    ln
                    for ln in sample_lines
                    if any(ev.kind == "unknown" for ev in brain.parser.feed_line(ln, ln))
                ]
                return {
                    "steps": steps,
                    "recall_res": recall_res,
                    "food_res": food_res,
                    "unknowns": unknowns,
                }

            out = asyncio.run(_run())
            corpse_after = brain.db.get_kv("corpse_recovery", {}) or {}
            regear_plan = brain.db.get_kv("regear_plan", None)
            recall_menu_learned = bool(brain.db.get_kv("plain_recall_sets_point_only", False))
            checks = [
                ("cleric_heals_not_flagged_low", "low_heals" not in lack_initial, f"lacking={lack_initial}, ok={ok_initial}"),
                ("expired_corpse_timer_cleared", not bool(corpse_after.get("active")), f"corpse_after={corpse_after}"),
                ("regear_plan_triggered", regear_plan is not None, f"regear_plan={regear_plan}"),
                ("no_corpse_recovery_loop_on_step2", len(out["steps"]) >= 2 and out["steps"][1].get("decision_task") != "corpse_recovery", f"step2={out['steps'][1] if len(out['steps']) > 1 else None}"),
                ("bare_recall_menu_not_false_success", (not out["recall_res"].get("recalled")) and recall_menu_learned, f"recall_res={out['recall_res']}"),
                ("create_food_stowed_and_eaten", bool(out["food_res"].satisfied) and not brain.combat.hunger_pending, f"food_res={out['food_res']}"),
                ("kzi_and_slist_lines_parsed", len(out["unknowns"]) == 0, f"unknowns={out['unknowns']}"),
            ]
            anoms = SimulationEvaluator.evaluate_brain_trace(brain=brain, steps=out["steps"], world=world, allow_unknown_lines=2)
            return _persist_scenario_result(
                ledger_db,
                scenario_name="loriska_kzi_cleric_recovery",
                mode="closed_loop_sim",
                seed=seed,
                steps=out["steps"],
                world=world,
                checks=checks,
                defects=anoms,
            )
        finally:
            brain.db.close()


BUILTIN_SIM_SCENARIOS: tuple[SimScenarioSpec, ...] = (
    SimScenarioSpec(
        name="replay_raw_telnet_stream",
        category="replay",
        description="Raw RFC854 Telnet bytes, ANSI, wrapped/fused prompts & combat replay",
        mode="replay",
        runner=_scenario_replay_raw_telnet_stream,
    ),
    SimScenarioSpec(
        name="combat_win_and_damage_verbs",
        category="combat",
        description="Closed-loop hunt, combat win, damage-verb learning & encounter logging",
        runner=_scenario_combat_win_and_damage_verbs,
    ),
    SimScenarioSpec(
        name="combat_burst_stun_and_flee",
        category="combat",
        description="High-burst ogre stun hold & emergency flee via CombatEngine",
        runner=_scenario_combat_burst_stun_and_flee,
    ),
    SimScenarioSpec(
        name="survival_healing_hunger_thirst_light_bp",
        category="survival",
        description="Hunger, thirst, light-out spare lantern & healing recovery loop",
        runner=_scenario_survival_healing_hunger_thirst_light_bp,
    ),
    SimScenarioSpec(
        name="death_corpse_recovery_and_avoidance",
        category="death_recovery",
        description="Death -> Recall respawn -> corpse timer priority & corpse recovery",
        allow_death=True,
        runner=_scenario_death_corpse_recovery_and_avoidance,
    ),
    SimScenarioSpec(
        name="blocked_locked_conditional_exits_and_gate",
        category="navigation",
        description="Closed/locked/keyed/boat exits & CommandGate repeat-loop prevention",
        runner=_scenario_blocked_locked_conditional_exits_and_gate,
    ),
    SimScenarioSpec(
        name="equipment_upgrade_and_weight_bags",
        category="equipment",
        description="Item identify, upgrade scoring/wield & bag carry management",
        runner=_scenario_equipment_upgrade_and_weight_bags,
    ),
    SimScenarioSpec(
        name="npc_tells_merchants_shops_currency",
        category="npc_and_shop",
        description="Merchant exclusion, shop list/buy, NPC tell vs player #botstop halt",
        runner=_scenario_npc_tells_merchants_shops_currency,
    ),
    SimScenarioSpec(
        name="quests_and_skills_training",
        category="quests_and_skills",
        description="Trainer practice/cap handling & quest clerk acceptance",
        runner=_scenario_quests_and_skills_training,
    ),
    SimScenarioSpec(
        name="limbo_hallucination_pager_and_disconnect",
        category="recovery",
        description="Limbo #2 escape, hallucination mind tend, multi-page pager & disconnect",
        runner=_scenario_limbo_hallucination_pager_disconnect,
    ),
    SimScenarioSpec(
        name="seeded_chaos_endurance",
        category="endurance",
        description="Seeded randomized perturbation repeatability & loop/safety check",
        chaos_mode=True,
        runner=_scenario_seeded_chaos_endurance,
    ),
    SimScenarioSpec(
        name="loriska_kzi_cleric_recovery",
        category="recovery",
        description="Offline replay of kzi.txt Lv5 Cleric recovery (expired corpse, bare recall menu, Cleric heals, create food full-pack stow)",
        runner=_scenario_loriska_kzi_cleric_recovery,
    ),
)


def run_all_simulation_scenarios(
    ledger_db: Optional[BotDatabase] = None,
    *,
    seed: int = 4242,
    scenario_filter: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Execute all built-in replay & closed-loop simulation scenarios safely offline."""
    results: list[dict[str, Any]] = []
    for spec in BUILTIN_SIM_SCENARIOS:
        if scenario_filter and spec.name not in scenario_filter:
            continue
        assert spec.runner is not None
        res = spec.runner(ledger_db, int(seed))
        results.append(res)

    passed = sum(1 for r in results if r["status"] == "PASS")
    failed = sum(1 for r in results if r["status"] != "PASS")
    total_checks_passed = sum(int(r.get("checks_passed") or 0) for r in results)
    total_checks_failed = sum(int(r.get("checks_failed") or 0) for r in results)
    defects = [
        {"scenario": r["scenario"], **d}
        for r in results
        for d in (r.get("defects") or [])
    ]
    return {
        "provenance": "simulated",
        "seed": int(seed),
        "total_scenarios": len(results),
        "scenarios_passed": passed,
        "scenarios_failed": failed,
        "checks_passed": total_checks_passed,
        "checks_failed": total_checks_failed,
        "all_passed": failed == 0 and len(defects) == 0,
        "results": results,
        "defects": defects,
    }


def _cli_main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Dawn of Demise Bot Offline Telnet Replay & Closed-Loop Simulation Runner"
    )
    parser.add_argument("--seed", type=int, default=4242, help="Deterministic PRNG seed")
    parser.add_argument("--db", default=None, help="Optional SQLite DB path for sim_verification_runs ledger")
    parser.add_argument("--scenario", action="append", default=None, help="Specific scenario name(s) to run")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary")
    args = parser.parse_args(argv)

    ledger_db = BotDatabase(args.db) if args.db else None
    try:
        summary = run_all_simulation_scenarios(
            ledger_db, seed=args.seed, scenario_filter=args.scenario
        )
    finally:
        if ledger_db is not None:
            ledger_db.close()

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            f"[Replay/Sim] Seed={summary['seed']} | Scenarios={summary['scenarios_passed']}/{summary['total_scenarios']} PASS | "
            f"Checks={summary['checks_passed']} pass, {summary['checks_failed']} fail (provenance=simulated)"
        )
        for r in summary["results"]:
            print(f"  [{r['status']:4s}] {r['scenario']} (steps={r['steps_executed']}, cmds={r['commands_issued']})")
            for d in r.get("defects") or []:
                print(f"      DEFECT: {d}")
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
