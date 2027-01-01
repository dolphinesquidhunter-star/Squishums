"""Asyncio brain for Dawn of Demise (Python 3.10+ stdlib only).

TCP JSON-line server on 127.0.0.1:4765 bridging Mudlet 5.0.2 to SQLite `dod_master.db`.
Enforces all Global Rules (1-9):
1. CommandGate is the ONLY path to send commands to the MUD.
2. Never invents commands/options/routes (PromptManager reads `help config` first).
3. Alignment monitoring via SurvivalPlanner.
4. Blood Point (bp) fatal-0 safety guard for Vampires/Demons.
5. 15-minute corpse recovery timer on death.
6. One character at a time; credentials strictly from gitignored local config, never logged.
7. Trusted-players-only follow, never attack players, never answer public chat.
8. Idle keepalive before hallucination/kick.
9. Resumable checkpoints in SQLite.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import hashlib as _hashlib
import json
import logging
import logging.handlers
import os
import random
import re
import secrets
import signal
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.blood import BloodConfig, BloodManager
from dod_bot_pkg.bootstrap import BootstrapManager
from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate, DIRECTION_COMMANDS
from dod_bot_pkg.config import (
    BotConfig,
    is_placeholder_profile,
    load_active_character_session,
    redact_secrets,
    resolve_bridge_config,
    resolve_db_path,
    resolve_mud_connection_config,
    scrub_log_text,
)
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import (
    EXCLUDED_NPC_ROLE_RE,
    HuntingManager,
    record_npc_instruction_from_line,
)
from dod_bot_pkg.integration import BotIntegrationHub
from dod_bot_pkg.knowledge import (
    KnowledgeManager,
    seed_cartobot_knowledge,
    seed_empirical_log_knowledge,
    seed_player_knowledge,
)
from dod_bot_pkg.knowledge_access import KnowledgeRepository
from dod_bot_pkg.ladder import AreaLadderManager, KnatSurveyManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.login import (
    FADING_WORLD_RE,
    HILOREX_NEW_CHAR_RE,
    LoginManager,
    LoginState,
    NAME_PROMPT_RE,
    PASSWORD_PROMPT_RE,
    PRESS_ENTER_RE,
    UNKNOWN_LOGIN_SCREEN_RE,
    scrub_sensitive_incoming_line,
)
from dod_bot_pkg.mapper import CLERK_MOB_RE, WorldMapper
from dod_bot_pkg.mastery import MasteryCoordinator
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.parser import (
    BOT_FPROMPT_RE,
    BOT_PROMPT_RE,
    HALLUC_RE,
    KNOWN_PLAYER_NAMES,
    LIGHT_OUT_RE,
    ParsedEvent,
    STUN_HOLD_SEC,
    StreamParser,
    is_boxed_help_line,
    is_non_mob_entity,
    is_pager_prompt,
    looks_like_prompt,
    normalize_boxed_help_text,
    split_fused_prompt_line,
    strip_ansi,
)
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.self_improver import SelfImprover
from dod_bot_pkg.prompt_manager import PromptManager
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.run_analyzer import RunAnalyzer
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.supervisor import ActivePlaySupervisor, LessonFixEngine
from dod_bot_pkg.supplies import SuppliesManager
from dod_bot_pkg.survival import (
    FEVER_TTL_SEC,
    SLEEP_FEVER_RE,
    SLEEP_HAZARD_RE,
    SurvivalPlanner,
)
from dod_bot_pkg.verification import VerificationCoordinator

logger = logging.getLogger("dod_brain")

PUBLIC_CHAT_CHANNELS = frozenset(
    {
        "chat",
        "gossip",
        "ooc",
        "auction",
        "shout",
        "yell",
        "music",
        "newbie",
        "quest",
        "gratz",
        "wartalk",
        "clantalk",
        "public",
    }
)


@dataclass
class _PendingCapture:
    command: str = ""
    lines: list[str] = field(default_factory=list)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    activity: asyncio.Event = field(default_factory=asyncio.Event)
    last_activity_ts: float = 0.0
    send_ts: float = 0.0
    first_reply_ts: Optional[float] = None
    pager_advances: int = 0
    ambient_prompts_ignored: int = 0


_UNSOLICITED_CAPTURE_NOISE_RE = re.compile(
    r"^(?:"
    r".+?\s+utters?\s+the\s+words?,?\s*['\"].+?['\"]\.?|"
    r"(?:The\s+)?magical\s+fire\s+crackles\.?|"
    r"The\s+sound\s+of\s+a\s+hammer\s+against\s+metal,?\s+comes\s+from\s+the\s+[a-z]+\.|"
    r"Your\s+(?:light\s+|serious\s+|critical\s+|mortal\s+)?wounds\s+(?:mend|begin to close)(?:\s+.*)?[.!]?|"
    r"You\s+(?:regenerate|are\s+a\s+mite\s+peckish|are\s+getting\s+thirsty|are\s+really\s+(?:hungry|thirsty)).*|"
    r"Your\s+mouth\s+is\s+parched\.|"
    r".+?\s+(?:arrives|appears|has\s+arrived|leaves)\b.*|"
    r"(?:Gurg|The\s+Avatar\s+of\s+Hilorex)\s+(?:glows|is\s+engulfed|is\s+surrounded|looks\s+up).*"
    r")$",
    re.IGNORECASE,
)

_ROOM_OR_INFO_CAPTURE_CMDS: frozenset[str] = frozenset(
    {
        "look", "l",
        "n", "north", "s", "south", "e", "east", "w", "west",
        "u", "up", "d", "down", "ne", "northeast", "nw", "northwest",
        "se", "southeast", "sw", "southwest",
        "score", "equipment", "eq", "inventory", "inv", "i",
        "practice", "prac", "affected", "affects", "where",
    }
)


_PRIVATE_CHAT_RE = re.compile(
    r"(?i)(?:\btells you\b|\bwhispers to you\b|\banswers your prayer\b|^\s*you tell\b|"
    r"^\s*\[(?:wiznet|imm|imms?|tell)\]|^\s*wiznet:|^\s*\w+\s+replies\b)"
)

_TELL_STOP_RE = re.compile(
    r"^([A-Z][A-Za-z0-9'-]{1,24})\s+tells\s+you(?:[.,:]|\s+['\"])"
)

_KNOWN_NPC_TELL_NAMES: frozenset[str] = frozenset(
    {
        "gurg",
        "oleidon",
        "hilorex",
        "avatar of hilorex",
        "knat",
    }
)

_WHO_ENTRY_RE = re.compile(
    r"^\[\s*\d+\s+[A-Za-z ]+\]\s+(?:([A-Za-z][A-Za-z0-9'-]+)'s\s+)?([A-Za-z][A-Za-z0-9'-]+)\b"
)

_PRAC_SECTION_RE = re.compile(
    r"^\[(?:SPELLS|SKILLS|WEAPONS|TRAPS|TONGUES)\]$",
    re.IGNORECASE,
)


def _is_private_chat_line(plain: str) -> bool:
    return bool(_PRIVATE_CHAT_RE.search(str(plain or "").strip()))


_SCORE_LINE_TRIGGER_RE = re.compile(
    r"\b(?:Name|Class|Race|Level|Align(?:ment)?|Strength|Dexterity|Constitution|"
    r"Intelligence|Wisdom|Charisma|Luck|Armor(?:\s+Class)?|Practice(?:s|\s+sessions?)?|"
    r"Train(?:s|\s+sessions?)?|Hitpoints|Hit\s*Points|Hp|Mana|Psi(?:onics)?|"
    r"Blood(?:\s+Points?)?|BP|Move(?:ment)?|Exp(?:erience)?|"
    r"Total\s+Copper|Platinum|Gold|Silver|Copper|Glory|Position)\s*:",
    re.IGNORECASE,
)


def configure_live_logging(
    log_path: str | Path = "dod_bot_live.log",
    *,
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 3,
    level: int = logging.INFO,
    target_logger: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """Configure idempotent console + rolling UTF-8 file logging for live bot visibility."""
    out_path = Path(log_path)
    if out_path.parent and str(out_path.parent) not in ("", "."):
        out_path.parent.mkdir(parents=True, exist_ok=True)
    lg = target_logger if target_logger is not None else logging.getLogger()
    if lg.level == logging.NOTSET or lg.level > level:
        lg.setLevel(level)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    has_stream = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        for h in lg.handlers
    )
    if not has_stream:
        sh = logging.StreamHandler()
        sh.setLevel(level)
        sh.setFormatter(fmt)
        lg.addHandler(sh)

    target_resolved = str(out_path.resolve())
    has_rotating = any(
        isinstance(h, logging.handlers.RotatingFileHandler)
        and str(Path(getattr(h, "baseFilename", "")).resolve()) == target_resolved
        for h in lg.handlers
    )
    if not has_rotating:
        fh = logging.handlers.RotatingFileHandler(
            str(out_path),
            maxBytes=max(1024, int(max_bytes)),
            backupCount=max(1, int(backup_count)),
            encoding="utf-8",
        )
        fh.setLevel(level)
        fh.setFormatter(fmt)
        lg.addHandler(fh)

    return {
        "log_path": str(out_path),
        "max_bytes": int(max_bytes),
        "backup_count": int(backup_count),
        "handlers": len(lg.handlers),
    }


class BotBrain:
    HTTP_HEARTBEAT_TIMEOUT_SEC: float = 15.0

    def __init__(
        self,
        config: Optional[BotConfig] = None,
        *,
        clock: Optional[Any] = None,
        wall_clock: Optional[Any] = None,
        simulation_isolated: bool = False,
        sim_transport_send: Optional[Any] = None,
        capture_recorder: Optional[Any] = None,
        require_existing_db: bool = False,
        verify_db_integrity: bool = False,
        require_populated_knowledge: bool = False,
    ) -> None:
        self.config = config or BotConfig()
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock
        self._simulation_isolated: bool = bool(simulation_isolated)
        self._sim_transport_send = sim_transport_send
        self._capture_recorder = capture_recorder
        self._require_existing_db: bool = bool(require_existing_db)
        self._verify_db_integrity: bool = bool(verify_db_integrity)
        self._require_populated_knowledge: bool = bool(require_populated_knowledge)
        self._shutdown_event: Optional[asyncio.Event] = None
        self.db = BotDatabase(
            self.config.db_path,
            wall_clock=self._wall_clock,
            require_existing=require_existing_db,
            verify_integrity=verify_db_integrity,
        )
        self.knowledge_repo = KnowledgeRepository(self.db)
        self.startup_knowledge_summary: Optional[dict[str, Any]] = None
        self.parser = StreamParser()

        self.writer: Optional[asyncio.StreamWriter] = None
        self._luasocket_last_seen: float = 0.0
        self._conn_config = resolve_mud_connection_config(self.config)
        self._bridge_config = resolve_bridge_config(self.config)
        if self._simulation_isolated:
            self._bridge_host = "simulation"
            self._bridge_port = 0
            self._bridge_token = ""
        else:
            self._bridge_host = str(self._bridge_config["host"])
            self._bridge_port = int(self._bridge_config["port"])
            self._bridge_token = str(self._bridge_config["bridge_token"] or "")
        self._http_session_id: Optional[str] = None
        self._http_session_token: Optional[str] = None
        self._http_session_active: bool = False
        self._http_heartbeat_seen: bool = False
        self._http_last_seen: float = 0.0
        self._http_outbound_queue: list[dict[str, Any]] = []
        self._http_outbound_event: asyncio.Event = asyncio.Event()
        self.runtime_phase: str = "mudlet_gameplay"
        self._dev_research_telnet: Optional[Any] = None
        self._dev_research_session: Optional[Any] = None
        self._char_creation_handler: Optional[Any] = None
        self.kill_switch_active: bool = True  # Requires #botstart from Mudlet
        self._pending_capture: Optional[_PendingCapture] = None
        self._cmd_lock = asyncio.Lock()
        self._login_lock = asyncio.Lock()
        self._login_queue: deque[str] = deque()
        self._login_worker_task: Optional[asyncio.Task[None]] = None
        self._last_activity_ts: float = self._clock()
        self._last_non_combat_send_ts: Optional[float] = None
        self._startup_task: Optional[asyncio.Task[None]] = None
        self.capture_idle_timeout: float = 8.0
        self.capture_post_line_idle_timeout: float = 1.5
        self.capture_max_timeout: float = 180.0
        self.last_raw_lines: deque[str] = deque(maxlen=10)
        self.last_recognised_prompt: str = "none"
        self.capture_timeout_count: int = 0
        self.consecutive_capture_timeouts: int = 0
        self.panel_alert: str = ""
        self._seen_unrecognised_prompts: set[str] = set()
        self.last_reconnect_sync_status: Optional[dict[str, Any]] = None
        self._wrapped_prompt_buf: Optional[str] = None
        self._wrapped_prompt_raw_buf: Optional[str] = None
        self.online_players: set[str] = set()
        self._passive_prac_lines: list[str] = []
        self._in_passive_prac: bool = False
        self._passive_help_lines: list[str] = []
        self._incapacitated_paused: bool = False
        self._user_botstop_tripped: bool = False
        self._mudlet_enabled_flag: bool = False
        self._mudlet_bridge_version: Optional[str] = None
        self._mudlet_supports_verify_mode: Optional[bool] = None
        self._last_pong_rx_ts: float = 0.0

        # Rule 6: Load active single character metadata (credentials redacted)
        self.session = load_active_character_session(
            self.config.profiles_path,
            self.config.credentials_path,
            env_path=self.config.env_file,
        )
        trusted = set(x.lower() for x in self.config.trusted_players)
        if self.session:
            trusted |= set(self.session.trusted_players)
            existing_state = self.db.get_character_state()
            existing_name = str(existing_state.get("char_name") or "").strip()
            prof_name = str(self.session.profile.name or "").strip()
            is_placeholder = is_placeholder_profile(self.session.profile)
            has_different_live_char = bool(
                existing_name
                and existing_name.lower() != "examplechar"
                and prof_name
                and existing_name.lower() != prof_name.lower()
            )
            if not is_placeholder and not has_different_live_char:
                seed_fields: dict[str, Any] = {}
                if not existing_name or existing_name.lower() == "examplechar":
                    seed_fields["char_name"] = prof_name
                if not existing_state.get("race") and self.session.profile.race:
                    seed_fields["race"] = self.session.profile.race
                # Fix 7: Never seed class_name from profile — read class_name live from `score`.
                if seed_fields:
                    self.db.update_character_vitals(**seed_fields)
        self.trusted_players: frozenset[str] = frozenset(trusted)

        # Rule 1: CommandGate is the ONLY command path
        self.gate = CommandGate(
            db=self.db,
            transport_send=self._transport_send_and_capture,
            is_stopped=lambda: self.kill_switch_active,
            clock=self._clock,
            wall_clock=self._wall_clock,
        )
        self.run_analyzer = RunAnalyzer(db=self.db, clock=self._clock)
        from dod_bot_pkg.world_intelligence import WorldIntelligenceEngine

        self.knowledge = KnowledgeManager(self.db, clock=self._wall_clock)
        if self.db.conn.execute(
            "SELECT 1 FROM knowledge_claims WHERE source_table = 'player_input' LIMIT 1"
        ).fetchone():
            self.knowledge_seed_summary = {"seeded": 0, "skipped_existing": True}
        else:
            self.knowledge_seed_summary = seed_player_knowledge(self.knowledge)
        self.world_intel = WorldIntelligenceEngine(self.db, wall_clock=self._wall_clock)
        self.startup_knowledge_summary = self.inspect_persistent_knowledge()
        self.run_analyzer.knowledge = self.knowledge
        self.run_analyzer.world_intel = self.world_intel
        self.cartobot_bundle_import_summary: Optional[dict[str, Any]] = None
        from dod_bot_pkg.cartobot_web import CartobotSyncConfig, CartobotSyncManager

        self.cartobot_sync = CartobotSyncManager(
            self.db,
            config=CartobotSyncConfig(
                enabled=bool(getattr(self.config, "cartobot_sync_enabled", False)),
            ),
            clock=self._clock,
            world_intel=self.world_intel,
        )
        self.cartobot_web_sync_summary: Optional[dict[str, Any]] = None
        self.survival = SurvivalPlanner(
            db=self.db,
            gate=self.gate,
            clock=self._clock,
            wall_clock=self._wall_clock,
            bp_safety_buffer=self.config.bp_safety_buffer,
            run_analyzer=self.run_analyzer,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
        )
        self.prompt_manager = PromptManager(db=self.db, gate=self.gate)
        self.crawler = MasterCrawler(
            db=self.db,
            gate=self.gate,
            is_stopped=lambda: self.kill_switch_active,
            quest_report_path=self.config.quest_report_path,
            is_captures_failing=lambda: self.consecutive_capture_timeouts > 0,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            wall_clock=self._wall_clock,
        )
        self.catalogue = CatalogueManager(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            clock=self._clock,
            config=self.config,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
        )
        self.blood = BloodManager(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            config=BloodConfig(
                low_bp_pct=self.config.blood_low_pct,
                target_bp_pct=self.config.blood_target_pct,
                safety_buffer=self.config.bp_safety_buffer,
                report_path=self.config.blood_report_path,
            ),
            clock=self._clock,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
        )
        self.skills = SkillsManager(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            blood=self.blood,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            wall_clock=self._wall_clock,
        )
        self.equipment = EquipmentManager(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            catalogue=self.catalogue,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            wall_clock=self._wall_clock,
        )
        self.supplies = SuppliesManager(
            db=self.db,
            gate=self.gate,
            equipment=self.equipment,
            report_path=self.config.supplies_report_path,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            wall_clock=self._wall_clock,
        )
        self.bosses = BossEngine(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            skills=self.skills,
            clock=self._clock,
            wall_clock=self._wall_clock,
            blood=self.blood,
            supplies=self.supplies,
            ankheg_min_level=self.config.ankheg_min_level,
            ankheg_farm_min_level=self.config.ankheg_farm_min_level,
            run_analyzer=self.run_analyzer,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
        )
        self.supplies.bosses = self.bosses
        self.catalogue.supplies = self.supplies
        self.survival.supplies = self.supplies
        self.area_readiness = AreaReadinessManager(
            db=self.db,
            equipment=self.equipment,
            survival=self.survival,
            bosses=self.bosses,
            blood=self.blood,
            supplies=self.supplies,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            ankheg_min_level=self.config.ankheg_min_level,
            wall_clock=self._wall_clock,
        )
        self.survival.area_readiness = self.area_readiness
        self.mapper = WorldMapper(
            db=self.db,
            gate=self.gate,
            is_stopped=lambda: self.kill_switch_active,
            emit_mudlet=self._write_json,
            clock=self._clock,
            wall_clock=self._wall_clock,
            bosses=self.bosses,
            ankheg_min_level=self.config.ankheg_min_level,
            catalogue=self.catalogue,
            area_readiness=self.area_readiness,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
        )
        self.survival.mapper = self.mapper
        self.ladder = AreaLadderManager(
            db=self.db,
            gate=self.gate,
            config=self.config,
            clock=self._clock,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
        )
        self.knat_survey = KnatSurveyManager(
            db=self.db,
            gate=self.gate,
            catalogue=self.catalogue,
            equipment=self.equipment,
            supplies=self.supplies,
            survival=self.survival,
            ladder=self.ladder,
            config=self.config,
            is_stopped=lambda: self.kill_switch_active,
            clock=self._clock,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            wall_clock=self._wall_clock,
        )
        self.combat = CombatEngine(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            catalogue=self.catalogue,
            clock=self._clock,
            wall_clock=self._wall_clock,
            default_observation_source="live",
            on_fight_finished=self._on_fight_finished,
            bosses=self.bosses,
            blood=self.blood,
            ladder=self.ladder,
            knat_survey=self.knat_survey,
            supplies=self.supplies,
            run_analyzer=self.run_analyzer,
            trusted_players=self.trusted_players,
            equipment=self.equipment,
            knowledge=self.knowledge,
            area_readiness=self.area_readiness,
            world_intel=self.world_intel,
        )
        self.learning = LearningEngine(
            db=self.db,
            knowledge_report_path=self.config.knowledge_report_path,
            equipment=self.equipment,
            bosses=self.bosses,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            clock=self._clock,
            wall_clock=self._wall_clock,
        )
        self.quests = QuestManager(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            learning=self.learning,
            catalogue=self.catalogue,
            combat=self.combat,
            skills=self.skills,
            bosses=self.bosses,
            quest_priority_min_level=self.config.quest_priority_min_level,
            quest_report_path=self.config.quest_report_path,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            wall_clock=self._wall_clock,
        )
        self.self_improver = SelfImprover(
            db=self.db,
            equipment=self.equipment,
            survival=self.survival,
            combat=self.combat,
            bosses=self.bosses,
            quests=self.quests,
            run_analyzer=self.run_analyzer,
            catalogue=self.catalogue,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            clock=self._clock,
            wall_clock=self._wall_clock,
        )
        self.learning.self_improver = self.self_improver
        self.login = LoginManager(
            db=self.db,
            gate=self.gate,
            session_provider=lambda: self.session,
            on_halt_and_report=self._on_login_halt,
            initially_logged_in=True,
        )
        self.lesson_engine = LessonFixEngine(
            self.db,
            gate=self.gate,
            config=self.config,
            clock=self._clock,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
        )
        self.equipment.lessons = self.lesson_engine
        self.hunting = HuntingManager(
            db=self.db,
            gate=self.gate,
            bosses=self.bosses,
            combat=self.combat,
            skills=self.skills,
            ladder=self.ladder,
            knat_survey=self.knat_survey,
            lessons=self.lesson_engine,
            area_readiness=self.area_readiness,
            learning=self.learning,
            catalogue=self.catalogue,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            ankheg_min_level=self.config.ankheg_min_level,
            wall_clock=self._wall_clock,
        )
        self.bootstrap = BootstrapManager(
            db=self.db,
            gate=self.gate,
            mapper=self.mapper,
            equipment=self.equipment,
            skills=self.skills,
            survival=self.survival,
            login=self.login,
            bosses=self.bosses,
            quests=self.quests,
            config=self.config,
            clock=self._clock,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
        )
        self.supervisor = ActivePlaySupervisor(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            mapper=self.mapper,
            hunting=self.hunting,
            equipment=self.equipment,
            skills=self.skills,
            quests=self.quests,
            learning=self.learning,
            bootstrap=self.bootstrap,
            combat=self.combat,
            blood=self.blood,
            lesson_engine=self.lesson_engine,
            config=self.config,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            clock=self._clock,
            wall_clock=self._wall_clock,
        )
        self.mastery = MasteryCoordinator(
            db=self.db,
            config=self.config,
            report_path=self.config.mastery_report_path,
            max_mortal_level=self.config.max_mortal_level,
            area_readiness=self.area_readiness,
            catalogue=self.catalogue,
            equipment=self.equipment,
            quests=self.quests,
            hunting=self.hunting,
            bosses=self.bosses,
            skills=self.skills,
            combat=self.combat,
            survival=self.survival,
            mapper=self.mapper,
            knat_survey=self.knat_survey,
            supervisor=self.supervisor,
            gate=self.gate,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            clock=self._clock,
        )
        self.learning.mastery = self.mastery
        self.planner = TaskPlanner(
            db=self.db,
            survival=self.survival,
            combat=self.combat,
            skills=self.skills,
            equipment=self.equipment,
            quests=self.quests,
            learning=self.learning,
            mapper=self.mapper,
            bosses=self.bosses,
            blood=self.blood,
            supplies=self.supplies,
            catalogue=self.catalogue,
            ladder=self.ladder,
            knat_survey=self.knat_survey,
            hunting=self.hunting,
            supervisor=self.supervisor,
            area_readiness=self.area_readiness,
            mastery=self.mastery,
            bootstrap=self.bootstrap,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            enforce_catalogue_phase=True,
            quest_priority_min_level=self.config.quest_priority_min_level,
        )
        self.orchestrator = BotOrchestrator(
            db=self.db,
            gate=self.gate,
            survival=self.survival,
            combat=self.combat,
            skills=self.skills,
            equipment=self.equipment,
            mapper=self.mapper,
            catalogue=self.catalogue,
            planner=self.planner,
            quests=self.quests,
            learning=self.learning,
            login=self.login,
            crawler=self.crawler,
            bosses=self.bosses,
            blood=self.blood,
            supplies=self.supplies,
            bootstrap=self.bootstrap,
            ladder=self.ladder,
            knat_survey=self.knat_survey,
            hunting=self.hunting,
            supervisor=self.supervisor,
            run_analyzer=self.run_analyzer,
            area_readiness=self.area_readiness,
            self_improver=self.self_improver,
            mastery=self.mastery,
            knowledge=self.knowledge,
            world_intel=self.world_intel,
            emit_status=self._write_json,
            is_stopped=lambda: self.kill_switch_active,
            diagnostics_provider=self.get_diagnostics,
            clock=self._clock,
            wall_clock=self._wall_clock,
        )
        from dod_bot_pkg.live_intelligence import LiveIntelligenceEngine

        self.live_intel = LiveIntelligenceEngine(
            self.db,
            simulation_isolated=self._simulation_isolated,
            clock=self._clock,
            wall_clock=self._wall_clock,
            capture_id_provider=lambda: getattr(self._capture_recorder, "capture_id", None),
            capture_seq_provider=lambda: int(getattr(self._capture_recorder, "seq", 0) or 0),
            active_secrets_provider=self._get_active_secrets,
        )
        self.gate.set_live_intelligence(self.live_intel)
        self.learning.live_intel = self.live_intel
        self.orchestrator.live_intel = self.live_intel
        self.verifier = VerificationCoordinator(self)
        self.integration = BotIntegrationHub(self, clock=self._clock)
        init_st = self.db.get_character_state()
        self.integration._last_room_key = init_st.get("room_key")
        self.integration._last_area = init_st.get("room_area")
        self.integration._last_level = int(init_st["level"]) if init_st.get("level") is not None else None

    def bind_command_gate(self, gate: CommandGate) -> CommandGate:
        """Bind a CommandGate consistently across BotBrain and every participating subsystem."""
        self.gate = gate
        gate.set_live_intelligence(getattr(self, "live_intel", None))
        for attr in (
            "survival",
            "prompt_manager",
            "crawler",
            "catalogue",
            "blood",
            "skills",
            "equipment",
            "supplies",
            "bosses",
            "mapper",
            "ladder",
            "knat_survey",
            "combat",
            "quests",
            "login",
            "lesson_engine",
            "hunting",
            "bootstrap",
            "supervisor",
            "mastery",
            "orchestrator",
            "planner",
        ):
            obj = getattr(self, attr, None)
            if obj is not None and hasattr(obj, "gate"):
                try:
                    setattr(obj, "gate", gate)
                except Exception:
                    pass
        sup_lessons = getattr(getattr(self, "supervisor", None), "lessons", None)
        if sup_lessons is not None:
            sup_lessons.gate = gate
        if getattr(self, "integration", None) is not None:
            self.integration.attach_subsystems()
        return gate

    def ensure_live_capture_started(self, *, label: str = "live_mud_session", source: str = "mudlet_bridge") -> Optional[str]:
        """Start an automatic raw incoming stream capture session once for live (non-isolated) runs."""
        if self._simulation_isolated:
            return None
        if self._capture_recorder is not None:
            return getattr(self._capture_recorder, "capture_id", None)
        from dod_bot_pkg.replay_sim import TelnetCaptureRecorder

        rec = TelnetCaptureRecorder(
            self.db,
            label=label,
            source=source,
            provenance="captured_raw",
            clock=self._clock,
            extra_secrets=self._get_active_secrets(),
        )
        cap_id = rec.start(metadata={"transport": self.active_transport_mode()})
        self._capture_recorder = rec
        return cap_id

    def on_raw_telnet_bytes(self, raw_bytes: bytes) -> None:
        """Record an exact raw incoming Telnet byte chunk once before line framing."""
        if not raw_bytes:
            return
        self.live_intel.observe_raw_bytes_chunk(raw_bytes)
        if self._capture_recorder is not None:
            try:
                self._capture_recorder.record_raw_bytes_chunk(raw_bytes)
            except Exception:
                pass

    def _get_active_secrets(self) -> list[str]:
        active: list[str] = []
        if self.session and self.session.credentials:
            pw = self.session.credentials.get_password_for_login()
            if pw:
                active.append(pw)
        if self._bridge_token:
            active.append(self._bridge_token)
        if self._http_session_token:
            active.append(self._http_session_token)
        return active

    def _is_http_bridge_active(self) -> bool:
        if not self._http_session_active:
            return False
        last_seen = float(self._http_last_seen or 0.0)
        if last_seen <= 0.0 and not self._http_heartbeat_seen:
            return False
        return (float(self._clock()) - last_seen) <= self.HTTP_HEARTBEAT_TIMEOUT_SEC

    def is_mudlet_gameplay_locked(self) -> bool:
        """Return True once Phase 2 (Mudlet-only autonomous gameplay) has locked out direct Telnet."""
        return bool(self.db.get_kv("mudlet_gameplay_locked", False))

    def attach_dev_research_telnet(
        self, client: Any, *, research_session: Optional[Any] = None
    ) -> None:
        """Attach the development-only direct Telnet client for Phase 1 research exclusively."""
        if self._simulation_isolated:
            raise RuntimeError("Cannot attach direct Telnet during simulation isolation")
        if self.is_mudlet_gameplay_locked():
            from dod_bot_pkg.dev_research import ResearchTransportDisabledError

            raise ResearchTransportDisabledError(
                "Direct Telnet research is disabled because Mudlet-only gameplay mode is active."
            )
        if (self.writer is not None and not self.writer.is_closing()) or self._is_http_bridge_active():
            raise RuntimeError("simultaneous_transport_forbidden:mudlet_active")
        if (
            self._dev_research_telnet is not None
            and self._dev_research_telnet is not client
            and self._dev_research_telnet.is_connected()
        ):
            raise RuntimeError("simultaneous_transport_forbidden:dev_telnet_active")
        if getattr(self, "orchestrator", None) is not None and self.orchestrator.running:
            raise RuntimeError("simultaneous_transport_forbidden:autonomous_gameplay_running")
        self._dev_research_telnet = client
        self._dev_research_session = research_session
        self.runtime_phase = "dev_research"

    def detach_dev_research_telnet(self, *, reason: str = "detached") -> None:
        """Detach the development-only direct Telnet client and return phase indicator to mudlet_gameplay."""
        _ = reason
        self._dev_research_telnet = None
        self.runtime_phase = "mudlet_gameplay"

    def attach_char_creation_handler(self, handler: Optional[Any]) -> None:
        """Attach a pre-login interactive character-creation line consumer."""
        self._char_creation_handler = handler

    def detach_char_creation_handler(self) -> None:
        """Detach the pre-login interactive character-creation handler."""
        self._char_creation_handler = None

    def use_character_session(self, session: Optional[Any]) -> None:
        """Explicitly switch BotBrain's in-memory session (e.g. Loriska <-> Vaelorik) with full transient reset."""
        next_name: Optional[str] = None
        if session is not None and getattr(session, "profile", None) is not None:
            next_name = getattr(session.profile, "name", None)
            if next_name and hasattr(self.db, "switch_active_character_snapshot"):
                try:
                    self.db.switch_active_character_snapshot(str(next_name))
                except Exception:
                    pass
        self.session = session
        trusted = set(x.lower() for x in self.config.trusted_players)
        if session is not None:
            trusted |= set(session.trusted_players)
        self.trusted_players = frozenset(trusted)

        # Reset transient in-memory parser & subsystem caches so zero state leaks between characters
        self.parser = StreamParser()
        self._pending_capture = None
        self._wrapped_prompt_buf = None
        self._in_passive_prac = False
        self._passive_prac_lines = []
        self._seen_unrecognised_prompts.clear()
        self.online_players.clear()
        self.last_reconnect_sync_status = None
        for attr in ("combat", "catalogue", "hunting", "skills", "supervisor", "orchestrator", "gate", "live_intel"):
            obj = getattr(self, attr, None)
            if obj is not None and hasattr(obj, "reset_transient_state"):
                try:
                    obj.reset_transient_state()
                except Exception:
                    pass
        hub = getattr(self, "integration", None)
        if hub is not None:
            hub.emit(
                "session_changed",
                {"char_name": next_name or self.db.get_character_state().get("char_name")},
                source="brain",
            )

    async def activate_mudlet_gameplay_mode(
        self, *, reason: str = "autonomous_gameplay_enabled"
    ) -> dict[str, Any]:
        """Explicit Phase 1 -> Phase 2 transition: disable direct Telnet for gameplay,
        close any open research socket, retain all persisted research knowledge, and
        enforce Mudlet bridge as the exclusive game connection."""
        prev_phase = self.runtime_phase
        telnet_disconnected = False
        if self._dev_research_session is not None:
            try:
                telnet_disconnected = bool(
                    await self._dev_research_session.on_disabled_by_gameplay_mode(reason)
                )
            except Exception:
                telnet_disconnected = False
        if self._dev_research_telnet is not None:
            try:
                telnet_disconnected = telnet_disconnected or bool(self._dev_research_telnet.is_connected())
                await self._dev_research_telnet.close(
                    reason=f"transition_to_mudlet_gameplay:{reason}",
                    notify_disconnect=False,
                )
            except Exception:
                pass
        self._dev_research_telnet = None
        self.runtime_phase = "mudlet_gameplay"
        self.db.set_kv("mudlet_gameplay_locked", True)
        if self._pending_capture is not None and self.active_transport_mode() not in ("luasocket", "http"):
            self._pending_capture.done.set()
            self._pending_capture = None
        record = self.db.record_transport_phase_transition(
            from_phase=prev_phase,
            to_phase="mudlet_gameplay",
            reason=reason,
            telnet_disconnected=telnet_disconnected,
            mudlet_exclusive=True,
        )
        self.db.set_kv("gameplay_mode_transition", record)
        logger.info(
            "Activated Mudlet-only autonomous gameplay mode (reason=%s, telnet_disconnected=%s).",
            reason,
            telnet_disconnected,
        )
        return record

    def reset_for_dev_research(
        self, *, confirm: str, reason: str = "manual_dev_reset"
    ) -> dict[str, Any]:
        """Explicit developer-only unlock to re-enter Phase 1 when Mudlet & gameplay are offline."""
        if confirm != "ENABLE_DEV_RESEARCH_ONLY":
            raise ValueError("Explicit confirmation token 'ENABLE_DEV_RESEARCH_ONLY' is required.")
        if (self.writer is not None and not self.writer.is_closing()) or self._is_http_bridge_active():
            raise RuntimeError("Cannot reset to dev research while Mudlet bridge is connected.")
        if getattr(self, "orchestrator", None) is not None and self.orchestrator.running:
            raise RuntimeError("Cannot reset to dev research while autonomous gameplay orchestrator is running.")
        prev_phase = self.runtime_phase
        self.db.set_kv("mudlet_gameplay_locked", False)
        return self.db.record_transport_phase_transition(
            from_phase=prev_phase,
            to_phase="dev_research",
            reason=reason,
            telnet_disconnected=False,
            mudlet_exclusive=False,
        )

    def active_transport_mode(self) -> str:
        """Return the single active transport ('luasocket'|'http'|'dev_telnet_research'|'simulation'|'none')."""
        if self._simulation_isolated:
            return "simulation" if self._sim_transport_send is not None else "none"
        if self.writer is not None and not self.writer.is_closing():
            return "luasocket"
        if self._is_http_bridge_active():
            return "http"
        if (
            self.runtime_phase == "dev_research"
            and not self.is_mudlet_gameplay_locked()
            and self._dev_research_telnet is not None
            and self._dev_research_telnet.is_connected()
        ):
            return "dev_telnet_research"
        return "none"

    def set_capture_recorder(self, recorder: Optional[Any]) -> None:
        """Attach or detach an optional raw Telnet / incoming stream capture recorder."""
        self._capture_recorder = recorder

    def bind_simulation_transport(self, transport_send: Optional[Any]) -> None:
        """Bind simulated transport strictly when Brain was created with simulation_isolated=True."""
        if not self._simulation_isolated:
            raise RuntimeError("Cannot bind simulation transport on non-isolated BotBrain")
        self._sim_transport_send = transport_send

    def get_diagnostics(self) -> dict[str, Any]:
        mode = self.active_transport_mode()
        return {
            "alert": self.panel_alert,
            "transport_mode": mode,
            "connection_mode": "mudlet",
            "runtime_phase": self.runtime_phase,
            "mudlet_gameplay_locked": self.is_mudlet_gameplay_locked(),
            "auth_required": bool(self._bridge_token),
            "last_recognised_prompt": self.last_recognised_prompt,
            "capture_timeout_count": self.capture_timeout_count,
            "consecutive_capture_timeouts": self.consecutive_capture_timeouts,
            "last_raw_lines": list(self.last_raw_lines),
            "live_intelligence": self.live_intel.get_summary() if getattr(self, "live_intel", None) is not None else {},
            "world_intelligence": self.world_intel.get_summary() if getattr(self, "world_intel", None) is not None else {},
        }

    def classify_operational_state(self) -> str:
        """Explicitly classify current runtime state across operational failure/run modes."""
        if not self.is_transport_connected():
            return "bridge_disconnected"
        if getattr(self, "login", None) is not None and not self.login.is_logged_in:
            return "game_disconnected"
        if getattr(self, "verifier", None) is not None and self.verifier.is_running():
            return "verifying"
        if getattr(self, "orchestrator", None) is not None and self.orchestrator.paused_stuck:
            return "paused_stuck"
        if self.kill_switch_active or not (getattr(self, "orchestrator", None) is not None and self.orchestrator.running):
            return "bot_stopped"
        return "running"

    def current_operating_mode(self) -> str:
        """Return active operating mode identifier without exposing secrets."""
        if self._simulation_isolated:
            return "offline_replay_sim"
        if getattr(self, "verifier", None) is not None and self.verifier.is_running():
            return "autonomous_verification"
        if self.runtime_phase == "dev_research" and not self.is_mudlet_gameplay_locked():
            return "dev_research"
        return "mudlet_gameplay"

    def get_operational_status_payload(self) -> dict[str, Any]:
        """Return sanitized, comprehensive operational telemetry for HTTP bridge & control console."""
        mode = self.active_transport_mode()
        transport_label = "disconnected" if mode == "none" else mode
        sess = getattr(self, "session", None)
        prof = getattr(sess, "profile", None) if sess is not None else None
        orch_payload = self.orchestrator.build_status_payload() if getattr(self, "orchestrator", None) is not None else {}
        verif_payload = self.verifier.get_status() if getattr(self, "verifier", None) is not None else {}
        login_mgr = getattr(self, "login", None)
        return {
            "service": "dod_brain",
            "pid": os.getpid(),
            "host": self._bridge_host,
            "port": self._bridge_port,
            "db_path": str(self.config.db_path),
            "db_ok": True,
            "operational_state": self.classify_operational_state(),
            "operating_mode": self.current_operating_mode(),
            "runtime_phase": self.runtime_phase,
            "mudlet_gameplay_locked": self.is_mudlet_gameplay_locked(),
            "bridge_connected": self.is_transport_connected(),
            "transport_mode": transport_label,
            "connection_mode": "mudlet",
            "auth_required": bool(self._bridge_token),
            "kill_switch": bool(self.kill_switch_active),
            "user_botstop_tripped": bool(self._user_botstop_tripped),
            "mudlet_enabled": bool(self._mudlet_enabled_flag),
            "mudlet_bridge_version": self._mudlet_bridge_version,
            "login_state": login_mgr.state.value if login_mgr is not None else "UNKNOWN",
            "mud_logged_in": bool(login_mgr.is_logged_in) if login_mgr is not None else False,
            "active_character": str(prof.name) if (prof is not None and prof.name) else None,
            "active_character_id": str(prof.profile_id) if (prof is not None and prof.profile_id) else None,
            "orchestrator": orch_payload,
            "verification": verif_payload,
            "diagnostics": self.get_diagnostics(),
            "knowledge_readiness": self.inspect_persistent_knowledge(),
        }

    def record_world_command_response(
        self, command: str, lines: list[str], *, provenance: str = "live_observation"
    ) -> bool:
        """Record an observed command response into WorldIntelligenceEngine without inventing syntax."""
        wi = getattr(self, "world_intel", None)
        if wi is None:
            return False
        return bool(wi.record_observed_command_response(command, lines, provenance=provenance))

    def _on_login_halt(self, reason: str) -> None:
        if "max_reconnect_attempts" in reason:
            self.learning.write_watchdog_report(
                reason, "Watchdog stopped bot after repeated failed reconnect attempts."
            )
        self.engage_botstop(reason)

    def _on_fight_finished(self, summary: dict[str, Any]) -> None:
        self.skills.record_post_fight(
            mob_name=summary["mob_name"],
            actions=summary["actions"],
            damage_dealt_events=summary["damage_dealt_events"],
            damage_taken=summary["damage_taken"],
            resource_used=summary["resource_used"],
            time_to_kill_sec=summary["time_to_kill_sec"],
            xp_gained=summary["xp_gained"],
            result=summary["result"],
            xp_penalty_detected=bool(summary.get("xp_penalty_detected", False)),
        )
        self.learning.feed_into_systems(skills=self.skills, combat=self.combat)
        if getattr(self, "integration", None) is not None:
            self.integration.emit("fight_finished", dict(summary), source="combat")

    # ------------------------------------------------------------------
    # Global Rule 7 & 8 behavioral guards
    # ------------------------------------------------------------------
    def can_follow_player(self, player_name: str) -> bool:
        return player_name.strip().lower() in self.trusted_players

    def can_attack_target(self, target_name: str, is_player: bool = False) -> bool:
        if is_player:
            return False
        return bool(target_name.strip())

    def should_answer_public_chat(self, channel: str, speaker: Optional[str] = None) -> bool:
        return False

    def is_transport_connected(self) -> bool:
        return self.active_transport_mode() != "none"

    def is_bridge_connected(self) -> bool:
        return self.is_transport_connected()

    def _drain_http_outbound(self) -> list[dict[str, Any]]:
        if not self._http_outbound_queue:
            self._http_outbound_event.clear()
            return []
        items = list(self._http_outbound_queue)
        self._http_outbound_queue.clear()
        self._http_outbound_event.clear()
        if self.kill_switch_active:
            items = [p for p in items if "cmd" not in p and p.get("type") != "cmd"]
        return items

    async def check_idle_keepalive(self) -> bool:
        """Rule 8: Stay active so idle hallucinations / disconnect kick do not occur."""
        if self.kill_switch_active or not self.is_bridge_connected():
            return False
        st = self.db.get_character_state()
        if st.get("in_combat"):
            return False
        if (self._clock() - self._last_activity_ts) < self.config.idle_keepalive_seconds:
            return False
        try:
            await self.gate.send("look", cooldown_key="brain:keepalive")
            self._last_activity_ts = self._clock()
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Single Authorized Transport (ONLY callable by CommandGate)
    # ------------------------------------------------------------------
    async def _write_json(self, payload: dict[str, Any]) -> None:
        if self._simulation_isolated:
            return
        if self.writer is not None and not self.writer.is_closing():
            data = (json.dumps(payload) + "\n").encode("utf-8")
            self.writer.write(data)
            await self.writer.drain()
            return
        if self._is_http_bridge_active():
            if len(self._http_outbound_queue) >= 500:
                # Preserve cmd/halt packets; drop stale status snapshots if queue grows
                self._http_outbound_queue = [
                    p for p in self._http_outbound_queue if p.get("type") != "status"
                ][-400:]
            self._http_outbound_queue.append(payload)
            self._http_outbound_event.set()

    def should_poll_score(self, state: Optional[dict[str, Any]] = None) -> bool:
        """Stop polling `score` when prompt data already supplies vitals & XP."""
        st = state if state is not None else self.db.get_character_state()
        has_vitals = (
            st.get("hp_cur") is not None
            and st.get("hp_max") is not None
            and st.get("mv_cur") is not None
        )
        has_xp = st.get("xp_cur") is not None or st.get("xp_needed") is not None
        return not (has_vitals and has_xp)

    def should_poll_look(self, state: Optional[dict[str, Any]] = None) -> bool:
        """Stop polling `look` when prompt room_vnum already matches a visited DB room."""
        st = state if state is not None else self.db.get_character_state()
        vnum = st.get("room_vnum")
        r_key = st.get("room_key")
        if vnum is None or not r_key:
            return True
        room = self.db.get_room(str(r_key))
        return not (room is not None and bool(room.get("visited")) and int(room["vnum"]) == int(vnum))

    async def _send_transport_command(self, command: str) -> None:
        if self._simulation_isolated:
            if self.writer is not None or self._http_session_active:
                raise RuntimeError("Isolation breach: live socket/HTTP session active during simulation")
            if self._sim_transport_send is None:
                raise ConnectionError("No simulated transport bound")
            await self._sim_transport_send(command)
            return
        mode = self.active_transport_mode()
        if mode in ("luasocket", "http"):
            payload: dict[str, Any] = {"cmd": command}
            if command == "":
                payload["allow_empty"] = True
            if command.strip().lower() == "quit":
                payload["expect_quit"] = True
            await self._write_json(payload)
            return
        if mode == "dev_telnet_research":
            if self.runtime_phase != "dev_research" or self.is_mudlet_gameplay_locked():
                from dod_bot_pkg.dev_research import ResearchTransportDisabledError

                raise ResearchTransportDisabledError(
                    "Direct Telnet research command blocked: Mudlet-only gameplay mode is active."
                )
            if self._dev_research_telnet is None or not self._dev_research_telnet.is_connected():
                raise ConnectionError("Direct Telnet research transport is not connected")
            await self._dev_research_telnet.send_command(command)
            return
        raise ConnectionError("No active Mudlet bridge transport connected")

    async def _send_pager_advance(self) -> None:
        if self._simulation_isolated:
            if self._sim_transport_send is not None:
                await self._sim_transport_send("")
            return
        mode = self.active_transport_mode()
        if mode in ("luasocket", "http"):
            await self._write_json({"cmd": "", "allow_empty": True})
            return
        if (
            mode == "dev_telnet_research"
            and self.runtime_phase == "dev_research"
            and not self.is_mudlet_gameplay_locked()
            and self._dev_research_telnet is not None
            and self._dev_research_telnet.is_connected()
        ):
            await self._dev_research_telnet.send_command("")

    async def _transport_send_and_capture(self, command: str) -> list[str]:
        """Private transport invoked exclusively by CommandGate."""
        if self.kill_switch_active or not self.is_transport_connected():
            return []

        state = self.db.get_character_state()
        in_combat = bool(state.get("in_combat")) or (self.combat.active_fight is not None)
        if not in_combat and self._last_non_combat_send_ts is not None:
            jitter = random.uniform(
                self.config.non_combat_min_delay,
                self.config.non_combat_max_delay,
            )
            elapsed_since = max(0.0, self._clock() - self._last_non_combat_send_ts)
            remaining = max(0.0, jitter - elapsed_since)
            if remaining > 0:
                await asyncio.sleep(remaining)
        if self.kill_switch_active or not self.is_transport_connected():
            return []

        async with self._cmd_lock:
            now_send = self._clock()
            cap = _PendingCapture(command=command.strip(), last_activity_ts=now_send, send_ts=now_send)
            self._pending_capture = cap
            await self._send_transport_command(command)
            self._last_activity_ts = self._clock()
            if not in_combat:
                self._last_non_combat_send_ts = self._clock()
            idle_sec = (
                self.capture_idle_timeout
                if self.login.is_logged_in
                else min(self.capture_idle_timeout, 2.5)
            )
            max_sec = (
                (max(self.capture_max_timeout, 300.0) if cap.command.lower().startswith("hlist") else self.capture_max_timeout)
                if self.login.is_logged_in
                else 15.0
            )
            start_ts = self._clock()
            timed_out = False
            try:
                while not cap.done.is_set():
                    if self.kill_switch_active or not self.is_bridge_connected():
                        break
                    elapsed_total = self._clock() - start_ts
                    if elapsed_total >= max_sec:
                        timed_out = True
                        safe_cmd = (
                            "***REDACTED***"
                            if (
                                self.session
                                and self.session.credentials
                                and command == self.session.credentials.get_password_for_login()
                            )
                            else command
                        )
                        logger.warning("Command capture timed out for: %s", safe_cmd)
                        break
                    has_lines = (cap.first_reply_ts is not None) or (len(cap.lines) > 0)
                    post_line_limit = self.capture_post_line_idle_timeout
                    if cap.command.lower().startswith("hlist") and post_line_limit >= 1.0:
                        post_line_limit = max(post_line_limit, 4.0)
                    current_idle_limit = (
                        min(idle_sec, post_line_limit)
                        if has_lines
                        else idle_sec
                    )
                    wait_budget = min(current_idle_limit, max(0.01, max_sec - elapsed_total))
                    cap.activity.clear()
                    if cap.done.is_set():
                        break
                    done_wait = asyncio.create_task(cap.done.wait())
                    act_wait = asyncio.create_task(cap.activity.wait())
                    try:
                        finished, pending = await asyncio.wait(
                            {done_wait, act_wait},
                            timeout=wait_budget,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                    except asyncio.CancelledError:
                        done_wait.cancel()
                        act_wait.cancel()
                        raise
                    if cap.done.is_set():
                        break
                    if not finished:
                        has_lines_now = (cap.first_reply_ts is not None) or (len(cap.lines) > 0)
                        if has_lines_now:
                            # At least one line arrived and no new lines for post-line idle window: end capture cleanly
                            cap.done.set()
                            break
                        timed_out = True
                        safe_cmd = (
                            "***REDACTED***"
                            if (
                                self.session
                                and self.session.credentials
                                and command == self.session.credentials.get_password_for_login()
                            )
                            else command
                        )
                        logger.warning("Command capture timed out for: %s", safe_cmd)
                        break
            finally:
                if self._pending_capture is cap:
                    self._pending_capture = None
                reply_ts = cap.first_reply_ts if cap.first_reply_ts is not None else self._clock()
                latency = max(0.0, reply_ts - cap.send_ts)
                safe_cmd = (
                    "***REDACTED***"
                    if (
                        self.session
                        and self.session.credentials
                        and command == self.session.credentials.get_password_for_login()
                    )
                    else command
                )
                try:
                    self.db.record_perf_metric(
                        "cmd_latency",
                        latency,
                        area=state.get("room_area"),
                        command=safe_cmd,
                        detail={"in_combat": in_combat, "lines": len(cap.lines)},
                    )
                except Exception:
                    pass
                if timed_out:
                    self.capture_timeout_count += 1
                    self.consecutive_capture_timeouts += 1
                    self.run_analyzer.record_timeout()
                    if getattr(self, "live_intel", None) is not None:
                        try:
                            self.live_intel.record_capture_timeout(
                                command=safe_cmd,
                                elapsed_sec=max(0.0, self._clock() - start_ts),
                                consecutive=self.consecutive_capture_timeouts,
                            )
                        except Exception:
                            pass
                    if self.consecutive_capture_timeouts >= 3:
                        await self._pause_on_consecutive_timeouts()
                elif cap.done.is_set():
                    self.consecutive_capture_timeouts = 0
            return cap.lines

    async def _pause_on_consecutive_timeouts(self) -> None:
        alert_msg = "NO GAME RESPONSES: check prompt or connection"
        self.panel_alert = alert_msg
        self.kill_switch_active = True
        self.crawler.pause("no_game_responses")
        self.orchestrator.stop("no_game_responses", kill_switch=True)
        self.orchestrator.panel_alert = alert_msg
        self.orchestrator.current_task = "PAUSED_NO_RESPONSE"
        self.orchestrator.current_reason = alert_msg
        self.db.set_kv("kill_switch_active", True)
        current = asyncio.current_task()
        if (
            self._startup_task is not None
            and not self._startup_task.done()
            and self._startup_task is not current
        ):
            self._startup_task.cancel()
        logger.warning("%s (after %d consecutive capture timeouts)", alert_msg, self.consecutive_capture_timeouts)
        await self.orchestrator.push_status_now()

    # ------------------------------------------------------------------
    # Kill switch (#botstop) & startup control
    # ------------------------------------------------------------------
    def halt_with_alert(self, alert_message: str, *, reason: str = "alert_stop") -> None:
        msg = scrub_log_text(str(alert_message or reason), extra_secrets=self._get_active_secrets())
        self.panel_alert = msg
        if getattr(self, "crawler", None) is not None:
            self.crawler.pause(reason)
        if getattr(self, "orchestrator", None) is not None:
            self.orchestrator.stop_with_alert(msg, reason=reason)
        self.engage_botstop(reason)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.orchestrator.push_status_now())
        except RuntimeError:
            pass

    def engage_botstop(self, reason: str) -> None:
        self.kill_switch_active = True
        if self._http_outbound_queue:
            self._http_outbound_queue = [
                p for p in self._http_outbound_queue if "cmd" not in p and p.get("type") != "cmd"
            ]
            if not self._http_outbound_queue:
                self._http_outbound_event.clear()
        self.orchestrator.stop(reason, kill_switch=True)
        if getattr(self, "combat", None) is not None and self.combat.active_fight is not None:
            self.combat.finalize_interrupted(f"botstop:{reason}")
        if self._pending_capture is not None:
            self._pending_capture.done.set()
            self._pending_capture = None
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if self._startup_task is not None and not self._startup_task.done() and self._startup_task is not current:
            self._startup_task.cancel()
        if getattr(self, "verifier", None) is not None and self.verifier.is_running():
            self.verifier.request_stop(reason)
        if getattr(self, "_dev_research_session", None) is not None:
            try:
                self._dev_research_session.on_botstop(reason)
            except Exception:
                pass
        self.db.set_kv("kill_switch_active", True)
        if getattr(self, "integration", None) is not None:
            self.integration.emit("botstop", {"reason": reason}, source="brain")
        logger.warning("KILL SWITCH ENGAGED (%s) — all bot sending halted.", reason)

    async def _inspect_score_step(self) -> tuple[bool, Optional[dict[str, Any]]]:
        """Run `score` and parse character stats, returning (ran_ok, parsed_updates)."""
        if (
            self.kill_switch_active
            or not self.login.is_logged_in
            or self.consecutive_capture_timeouts > 0
        ):
            return False, None
        try:
            res = await self.gate.send("score", cooldown_key="startup:score", respect_cooldown=False)
            if self._login_worker_task is not None and not self._login_worker_task.done():
                await self._login_worker_task
            if self.kill_switch_active or not self.login.is_logged_in:
                return False, None
            if res.outcome == "ok" and res.lines:
                parsed = self.supplies.parse_score_stats(res.lines)
                return True, parsed
            logger.info("Startup score inspection incomplete (%s)", res.outcome)
        except Exception as exc:
            logger.info("Skipping startup score inspection (%s)", exc)
        return False, None

    async def _inspect_eq_inv_and_room(self) -> dict[str, bool]:
        steps = {"equipment": False, "inventory": False, "mapper": False}
        for cmd, handler, cd_key in (
            ("equipment", self.equipment.parse_equipment_output, "startup:equipment"),
            ("inventory", self.equipment.parse_inventory_output, "startup:inventory"),
        ):
            if (
                self.kill_switch_active
                or not self.login.is_logged_in
                or self.consecutive_capture_timeouts > 0
            ):
                break
            try:
                res = await self.gate.send(cmd, cooldown_key=cd_key, respect_cooldown=False)
                if self._login_worker_task is not None and not self._login_worker_task.done():
                    await self._login_worker_task
                if self.kill_switch_active or not self.login.is_logged_in:
                    break
                if res.outcome == "ok" and res.lines:
                    parsed_out = handler(res.lines)
                    if cmd == "equipment" and isinstance(parsed_out, dict):
                        self.db.set_kv("equipped_slot_count", len(parsed_out))
                    steps[cmd] = True
                else:
                    logger.info("Startup %s inspection incomplete (%s)", cmd, res.outcome)
            except Exception as exc:
                logger.info("Skipping startup %s inspection (%s)", cmd, exc)
        if (
            self.login.is_logged_in
            and not self.kill_switch_active
            and self.consecutive_capture_timeouts == 0
        ):
            try:
                room_res = await self.mapper.sync_current_room()
                if self._login_worker_task is not None and not self._login_worker_task.done():
                    await self._login_worker_task
                if self.login.is_logged_in and not self.kill_switch_active:
                    if isinstance(room_res, dict):
                        steps["mapper"] = bool(room_res.get("synced", True))
                    else:
                        steps["mapper"] = bool(room_res)
            except Exception as exc:
                logger.info("Skipping startup room sync (%s)", exc)
        if getattr(self, "integration", None) is not None:
            if steps.get("equipment"):
                self.integration.emit("equipment_changed", {"source": "startup_inspect"}, source="brain")
            if steps.get("inventory"):
                self.integration.emit("inventory_changed", {"source": "startup_inspect"}, source="brain")
        return steps

    async def _inspect_live_character_state(self) -> dict[str, Any]:
        steps: dict[str, bool] = {
            "score": False,
            "equipment": False,
            "inventory": False,
            "mapper": False,
        }
        if self.kill_switch_active or not self.login.is_logged_in:
            return {
                "complete": False,
                "steps": steps,
                "failed_steps": ["not_ready"],
            }
        score_ok, _ = await self._inspect_score_step()
        steps["score"] = score_ok
        rest = await self._inspect_eq_inv_and_room()
        steps.update(rest)
        failed_steps = [name for name, ok_step in steps.items() if not ok_step]
        return {
            "complete": len(failed_steps) == 0,
            "steps": steps,
            "failed_steps": failed_steps,
        }

    _PERSISTENT_KNOWLEDGE_THRESHOLDS: dict[str, int] = {
        "skills": 1000,
        "skills_classes": 13,
        "help_topics": 700,
        "help_entry_archive": 700,
        "hlist_manifest": 700,
        "command_capabilities": 100,
        "areas": 150,
        "quest_catalog": 50,
        "cartobot_areas": 46,
        "cartobot_rooms": 2500,
        "cartobot_exits": 6000,
        "cartobot_mobs": 800,
        "cartobot_items": 700,
        "cartobot_repository_records": 5900,
        "cartobot3_source_present": 1,
        "map_svg": 46,
        "map_dot": 15,
        "screenshot": 124,
        "knowledge_claims": 100,
        "world_knowledge_entries": 100,
        "squishums_search_documents": 1000,
        "squishums_query_templates": 5,
    }

    def inspect_persistent_knowledge(self) -> dict[str, Any]:
        """Read-only inspection of already-populated persistent game & Cartobot knowledge."""
        counts: dict[str, int] = {}
        table_queries = (
            ("skills", "SELECT COUNT(*) FROM skills"),
            ("skills_classes", "SELECT COUNT(DISTINCT LOWER(class)) FROM skills"),
            ("help_topics", "SELECT COUNT(*) FROM help_topics"),
            ("help_entry_archive", "SELECT COUNT(*) FROM help_entry_archive"),
            ("hlist_manifest", "SELECT COUNT(*) FROM hlist_manifest"),
            ("command_capabilities", "SELECT COUNT(*) FROM command_capabilities"),
            ("areas", "SELECT COUNT(*) FROM areas"),
            ("quest_catalog", "SELECT COUNT(*) FROM quest_catalog"),
            ("cartobot_areas", "SELECT COUNT(*) FROM cartobot_areas"),
            ("cartobot_rooms", "SELECT COUNT(*) FROM cartobot_rooms"),
            ("cartobot_exits", "SELECT COUNT(*) FROM cartobot_exits"),
            ("cartobot_mobs", "SELECT COUNT(*) FROM cartobot_mobs"),
            ("cartobot_items", "SELECT COUNT(*) FROM cartobot_items"),
            ("cartobot_repository_records", "SELECT COUNT(*) FROM cartobot_repository_records"),
            ("knowledge_claims", "SELECT COUNT(*) FROM knowledge_claims"),
            ("world_knowledge_entries", "SELECT COUNT(*) FROM world_knowledge_entries"),
            ("squishums_search_documents", "SELECT COUNT(*) FROM squishums_search_documents"),
            ("squishums_query_templates", "SELECT COUNT(*) FROM squishums_query_templates"),
        )
        for key, sql in table_queries:
            try:
                row = self.db.conn.execute(sql).fetchone()
                counts[key] = int(row[0]) if row else 0
            except Exception:
                counts[key] = 0

        for asset_type in ("map_svg", "map_dot", "screenshot"):
            try:
                row = self.db.conn.execute(
                    "SELECT COUNT(*) FROM cartobot_repository_map_assets WHERE asset_type = ?",
                    (asset_type,),
                ).fetchone()
                counts[asset_type] = int(row[0]) if row else 0
            except Exception:
                counts[asset_type] = 0

        # Historical Cartobot rows are not proof that the authoritative Cartobot (3)
        # source was imported. Require a current source file and matching importer ledger.
        cartobot3_ready = False
        try:
            from dod_bot_pkg.cartobot_importer import (
                CARTOBOT_IMPORTER_VERSION,
                compute_cartobot_effective_source_hash,
                resolve_cartobot_bundle_path,
            )

            source_path = resolve_cartobot_bundle_path()
            ledger = self.db.get_kv("cartobot_bundle_import_ledger", {}) or {}
            if isinstance(ledger, dict) and source_path.is_file():
                source_hash = _hashlib.sha256(source_path.read_bytes()).hexdigest()
                effective_hash = compute_cartobot_effective_source_hash(source_path, source_hash)
                ledger_path = Path(str(ledger.get("bundle_path") or "")).expanduser()
                cartobot3_ready = bool(
                    ledger.get("cartobot_3_present") is True
                    and ledger.get("importer_version") == CARTOBOT_IMPORTER_VERSION
                    and ledger.get("bundle_hash") == source_hash
                    and ledger.get("effective_source_hash") == effective_hash
                    and ledger_path.exists()
                    and ledger_path.resolve() == source_path.resolve()
                )
        except Exception as exc:
            logger.debug("Authoritative Cartobot (3) readiness check failed: %s", exc)
        counts["cartobot3_source_present"] = int(cartobot3_ready)

        missing: list[str] = []
        for metric, minimum in self._PERSISTENT_KNOWLEDGE_THRESHOLDS.items():
            actual = int(counts.get(metric, 0))
            if actual < int(minimum):
                missing.append(f"{metric}:{actual}<{minimum}")

        total_present = sum(counts.values())
        ready = len(missing) == 0
        if ready:
            status = "ready"
        elif total_present == 0:
            status = "empty"
        else:
            status = "partial"
        return {
            "status": status,
            "ready": ready,
            "missing": missing,
            "counts": counts,
            "thresholds": dict(self._PERSISTENT_KNOWLEDGE_THRESHOLDS),
            "repository_available": bool(getattr(self, "knowledge_repo", None) and self.knowledge_repo.available),
        }

    def check_runtime_knowledge_readiness(self) -> dict[str, Any]:
        """Alias returning inspect_persistent_knowledge() summary for startup/API readiness checks."""
        summary = self.inspect_persistent_knowledge()
        self.startup_knowledge_summary = summary
        return summary

    def verify_local_runtime_db(self, *, fail_if_unpopulated: bool = False) -> dict[str, Any]:
        """Verify SQLite integrity, schema readiness, and populated dod_master.db thresholds."""
        schema_report = self.db.verify_schema_and_integrity()
        knowledge_report = self.inspect_persistent_knowledge()
        self.startup_knowledge_summary = knowledge_report
        ready = bool(schema_report.get("ok")) and bool(knowledge_report.get("ready"))
        if not schema_report.get("ok"):
            raise RuntimeError(
                f"Local database schema/integrity verification failed: {schema_report}"
            )
        if fail_if_unpopulated and not ready:
            missing_preview = ", ".join(list(knowledge_report.get("missing") or [])[:8])
            raise RuntimeError(
                f"Local database is not populated to runtime thresholds ({missing_preview}); rebuild dod_master.db via scripts/build_master_db.py."
            )
        return {
            "ok": ready,
            "db_path": self.db.db_path,
            "schema": schema_report,
            "knowledge": knowledge_report,
            "cartobot_sync_enabled": bool(getattr(self.cartobot_sync.config, "enabled", False)),
        }

    async def _startup_minimal_knowledge(self) -> None:
        """Fallback minimal help/areas lookup only if persistent knowledge tables are unpopulated."""
        st = self.db.get_character_state()
        char_class = str(st.get("class_name") or "").strip()
        cmds_to_run: list[tuple[Optional[str], str]] = []
        if char_class:
            cls_cmd = f"help '{char_class}'" if " " in char_class else f"help {char_class}"
            cmds_to_run.append((char_class.upper(), cls_cmd))
        cmds_to_run.append((None, "areas"))

        for help_kw, cmd in cmds_to_run:
            if (
                self.kill_switch_active
                or not self.login.is_logged_in
                or self.consecutive_capture_timeouts > 0
            ):
                break
            if self.db.has_command_capture(cmd):
                continue
            try:
                res = await self.gate.send(
                    cmd, cooldown_key=f"startup:{cmd.lower()}", respect_cooldown=False
                )
                if res.outcome == "ok" and res.lines:
                    raw_ansi = "\n".join(res.lines)
                    plain_lines = [strip_ansi(l) for l in res.lines]
                    plain = "\n".join(plain_lines)
                    self.db.save_command_capture(cmd, raw_ansi, plain)
                    if help_kw is not None:
                        self.db.upsert_help_topic(
                            primary_keyword=help_kw,
                            min_level=0,
                            aliases=[help_kw],
                            keywords_raw=help_kw,
                            body_raw_ansi=raw_ansi,
                            body_plain=plain,
                        )
                    elif cmd == "areas" and hasattr(self.crawler, "_ingest_generic_index_lines"):
                        try:
                            self.crawler._ingest_generic_index_lines("areas", res.lines, plain_lines)
                        except Exception:
                            pass
                    if getattr(self, "integration", None) is not None:
                        self.integration.emit("discovery_updated", {"command": cmd, "topic": help_kw}, source="brain")
            except Exception as exc:
                logger.info("Skipping startup %s (%s)", cmd, exc)

    async def _startup_sequence(self) -> None:
        try:
            if not self.login.is_logged_in and not self.kill_switch_active:
                await self.login.ensure_logged_in()
            if self.login.is_logged_in and not self.kill_switch_active:
                # 1. `score` first — identify live class & level before anything else
                score_ok, score_parsed = await self._inspect_score_step()
                if not self.login.is_logged_in and not self.kill_switch_active:
                    ok_relogin = await self.login.ensure_logged_in()
                    if ok_relogin and not self.kill_switch_active:
                        score_ok, score_parsed = await self._inspect_score_step()

                if self.login.is_logged_in and not self.kill_switch_active:
                    st_score = self.db.get_character_state()
                    missing_identity = (
                        not str(st_score.get("class_name") or "").strip()
                        or st_score.get("level") is None
                    )
                    unreadable_reply = bool(
                        score_ok
                        and score_parsed is not None
                        and (
                            not str(score_parsed.get("class_name") or "").strip()
                            or score_parsed.get("level") is None
                        )
                    )
                    if missing_identity or unreadable_reply:
                        self.halt_with_alert(
                            "Character class or level unreadable from score — bot stopped",
                            reason="score_unreadable",
                        )
                        return

                # 2. Prompt & config check
                if self.login.is_logged_in and not self.kill_switch_active:
                    try:
                        await self.prompt_manager.apply_verified_bot_config()
                    except Exception as exc:
                        logger.info("Skipping pre-crawl config flags (%s)", exc)
                    try:
                        if int(self.db.get_character_state().get("prompt_verified") or 0) == 0:
                            await self.prompt_manager.verify_and_enable_bot_prompts()
                    except Exception as exc:
                        logger.info("Skipping prompt auto-setup (%s)", exc)

                # 3. Equipment, inventory & `look` (room sync)
                if (
                    self.login.is_logged_in
                    and not self.kill_switch_active
                    and self.consecutive_capture_timeouts == 0
                ):
                    await self._inspect_eq_inv_and_room()

            # 4. Run fallback minimal help/areas ONLY when DB is unpopulated (populated dod_master.db skips this cleanly)
            k_summary = self.inspect_persistent_knowledge()
            has_populated_basics = bool(
                k_summary.get("ready")
                or (
                    int((k_summary.get("counts") or {}).get("help_topics", 0)) > 0
                    and int((k_summary.get("counts") or {}).get("areas", 0)) > 0
                )
            )
            if (
                not has_populated_basics
                and self.login.is_logged_in
                and not self.kill_switch_active
                and self.consecutive_capture_timeouts == 0
            ):
                await self._startup_minimal_knowledge()

            if (
                self.login.is_logged_in
                and not self.kill_switch_active
                and self.consecutive_capture_timeouts == 0
            ):
                try:
                    await self.combat.sync_affects(force=True)
                    if getattr(self, "orchestrator", None) is not None:
                        self.orchestrator._last_affects_sync_ts = self.orchestrator._clock()
                except Exception as exc:
                    logger.debug("Skipping startup affects sync (%s)", exc)
            if (
                self.login.is_logged_in
                and not self.kill_switch_active
                and self.consecutive_capture_timeouts == 0
            ):
                try:
                    if self.skills.gate is not self.gate:
                        self.skills.gate = self.gate
                    await self.skills.sync_practice_status(force=True)
                except Exception as exc:
                    logger.debug("Skipping startup practice sync (%s)", exc)
            if (
                self.login.is_logged_in
                and not self.kill_switch_active
                and self.consecutive_capture_timeouts == 0
            ):
                self.startup_knowledge_summary = self.inspect_persistent_knowledge()
                try:
                    self.survival.learn_regen_rooms_from_help()
                except Exception:
                    pass
                self.self_improver.recheck_blocked_goals()
            if self.login.is_logged_in and not self.kill_switch_active:
                self.orchestrator.start("#botstart")
                self.orchestrator.start_background_tasks()
        except asyncio.CancelledError:
            pass

    def assimilate_repository_knowledge(self) -> dict[str, Any]:
        """Deprecated offline helper: normal runtime relies solely on prebuilt `dod_master.db`."""
        import hashlib as _hashlib
        import warnings as _warnings
        from pathlib import Path as _Path

        _warnings.warn(
            "assimilate_repository_knowledge() is deprecated for runtime; build dod_master.db offline via scripts/build_master_db.py.",
            DeprecationWarning,
            stacklevel=2,
        )
        logger.warning("Deprecated assimilate_repository_knowledge() called; normal runtime uses prebuilt dod_master.db.")
        self.empirical_knowledge_seed_summary = seed_empirical_log_knowledge(self.knowledge)
        if not self.db.conn.execute(
            "SELECT 1 FROM knowledge_claims WHERE source_table = 'cartobot_source_bundle' LIMIT 1"
        ).fetchone():
            self.cartobot_knowledge_seed_summary = seed_cartobot_knowledge(self.knowledge)
        _synced_new_knowledge = False
        _slist_summary: Optional[dict[str, Any]] = None

        # Preload full Lv1-100 slist unlocks for all 13 DoD classes (idempotent by file hash)
        try:
            from dod_bot_pkg.skills import import_slist_capture

            _slist_path = _Path(__file__).resolve().parent.parent / "2026-12-20#23-05-18.txt"
            if _slist_path.is_file():
                _shash = _hashlib.sha256(_slist_path.read_bytes()).hexdigest()
                _sledger = self.db.get_kv("slist_capture_import_ledger")
                if not isinstance(_sledger, dict) or _sledger.get("file_hash") != _shash:
                    _slist_summary = import_slist_capture(self.db, capture_path=_slist_path)
                    if _slist_summary.get("imported"):
                        self.db.set_kv(
                            "slist_capture_import_ledger",
                            {
                                "file_hash": _shash,
                                "path": str(_slist_path),
                                "classes": _slist_summary.get("classes"),
                                "total_entries": _slist_summary.get("total_entries"),
                            },
                        )
                        _synced_new_knowledge = True
                else:
                    _slist_summary = {"imported": False, "reason": "already_up_to_date", "file_hash": _shash}
        except Exception as exc:
            logger.debug("Skipping startup slist capture import (%s)", exc)
        self.slist_import_summary = _slist_summary

        try:
            from dod_bot_pkg.egg_importer import (
                EGG_IMPORTER_VERSION,
                import_egg_knowledge,
                resolve_egg_path,
            )

            _egg_ledger = self.db.get_kv("egg_import_ledger")
            _epath = resolve_egg_path()
            if _epath.exists():
                _egg_hash = _hashlib.sha256(_epath.read_bytes()).hexdigest()
                if (
                    not isinstance(_egg_ledger, dict)
                    or _egg_ledger.get("importer_version") != EGG_IMPORTER_VERSION
                    or _egg_ledger.get("file_hash") != _egg_hash
                ):
                    self.egg_import_summary = import_egg_knowledge(
                        self.knowledge,
                        egg_path=_epath,
                        run_indexers=True,
                        world_intel=self.world_intel,
                    )
                    _synced_new_knowledge = True
        except Exception as exc:
            logger.debug("Skipping egg.txt import (%s)", exc)

        try:
            from dod_bot_pkg.cartobot_importer import (
                CARTOBOT_IMPORTER_VERSION,
                compute_cartobot_effective_source_hash,
                import_cartobot_bundle,
                resolve_cartobot_bundle_path,
            )

            _ledger = self.db.get_kv("cartobot_bundle_import_ledger")
            _bpath = resolve_cartobot_bundle_path()
            if _bpath.exists():
                _bhash = _hashlib.sha256(_bpath.read_bytes()).hexdigest()
                _eff_hash = compute_cartobot_effective_source_hash(_bpath, _bhash)
                if (
                    not isinstance(_ledger, dict)
                    or _ledger.get("importer_version") != CARTOBOT_IMPORTER_VERSION
                    or _ledger.get("bundle_hash") != _bhash
                    or _ledger.get("effective_source_hash") != _eff_hash
                ):
                    self.cartobot_bundle_import_summary = import_cartobot_bundle(
                        self.knowledge,
                        bundle_path=_bpath,
                    )
                    _synced_new_knowledge = True
        except Exception as exc:
            logger.debug("Skipping Cartobot bundle import (%s)", exc)

        try:
            if bool(getattr(self.cartobot_sync.config, "enabled", False)):
                self.cartobot_web_sync_summary = self.cartobot_sync.sync_if_due()
            else:
                self.cartobot_web_sync_summary = {"synced": False, "reason": "local_only_runtime_disabled"}
        except Exception as exc:
            logger.debug("Skipping Cartobot web sync (%s)", exc)
        try:
            if _synced_new_knowledge or not self.db.get_kv("knowledge_world_intel_synced_v1"):
                self.world_intel.sync_to_knowledge_manager(self.knowledge)
                self.db.set_kv("knowledge_world_intel_synced_v1", True)
        except Exception as exc:
            logger.debug("Skipping WorldIntel->Knowledge sync (%s)", exc)
        self.survival.learn_regen_rooms_from_help()
        return {
            "slist": self.slist_import_summary,
            "egg": getattr(self, "egg_import_summary", None),
            "cartobot": getattr(self, "cartobot_bundle_import_summary", None),
        }

    async def _reconnect_and_sync_affects(self) -> dict[str, Any]:
        ok = await self.login.ensure_logged_in()
        if not ok or self.kill_switch_active:
            status: dict[str, Any] = {
                "logged_in": bool(ok),
                "complete": False,
                "partial": False,
                "steps": {
                    "score": False,
                    "equipment": False,
                    "inventory": False,
                    "mapper": False,
                    "affects": False,
                },
                "failed_steps": ["login" if not ok else "kill_switch"],
            }
            self.last_reconnect_sync_status = status
            self.db.set_kv("last_reconnect_sync", status)
            return status

        inspect_res = await self._inspect_live_character_state()
        steps = dict(inspect_res["steps"])
        affects_ok = False
        if not self.kill_switch_active and self.consecutive_capture_timeouts == 0:
            try:
                aff_res = await self.combat.sync_affects(force=True)
                if getattr(self, "orchestrator", None) is not None:
                    self.orchestrator._last_affects_sync_ts = self.orchestrator._clock()
                if isinstance(aff_res, dict):
                    affects_ok = bool(aff_res.get("synced", True))
                else:
                    affects_ok = bool(aff_res)
            except Exception as exc:
                logger.warning("Reconnect affects sync failed (%s)", exc)
        steps["affects"] = affects_ok
        practice_sync: dict[str, Any] = {"synced": False, "reason": "skipped"}
        if not self.kill_switch_active and self.consecutive_capture_timeouts == 0:
            try:
                if self.skills.gate is not self.gate:
                    self.skills.gate = self.gate
                practice_sync = await self.skills.sync_practice_status(force=True)
            except Exception as exc:
                logger.warning("Reconnect practice sync failed (%s)", exc)
                practice_sync = {"synced": False, "reason": str(exc)}
        failed_steps = [name for name, ok_step in steps.items() if not ok_step]
        complete = len(failed_steps) == 0
        partial = (not complete) and any(steps.values())
        status = {
            "logged_in": True,
            "complete": complete,
            "partial": partial,
            "steps": steps,
            "failed_steps": failed_steps,
            "practice_sync": practice_sync,
        }
        self.last_reconnect_sync_status = status
        self.db.set_kv("last_reconnect_sync", status)
        if not complete:
            logger.warning(
                "Reconnect state reconciliation incomplete (failed=%s)",
                ",".join(failed_steps),
            )
        if getattr(self, "integration", None) is not None:
            self.integration.emit("reconnected", status, source="brain")
        return status

    def start_autonomous_if_ready(self) -> None:
        if self.kill_switch_active or not self.is_bridge_connected():
            return
        if self.active_transport_mode() == "dev_telnet_research" or self.runtime_phase == "dev_research":
            logger.warning("Blocked autonomous gameplay start during development-only direct Telnet research phase.")
            return
        self.startup_knowledge_summary = self.inspect_persistent_knowledge()
        enforce_readiness = bool(
            self._require_populated_knowledge
            or self._require_existing_db
            or self._verify_db_integrity
        )
        if enforce_readiness and not self.startup_knowledge_summary.get("ready"):
            missing_preview = ", ".join(list(self.startup_knowledge_summary.get("missing") or [])[:6])
            self.halt_with_alert(
                f"Persistent knowledge incomplete ({missing_preview}) — rebuild dod_master.db first.",
                reason="persistent_knowledge_incomplete",
            )
            return
        self.consecutive_capture_timeouts = 0
        self.panel_alert = ""
        self.crawler.resume()
        self.orchestrator.kill_switch_active = False
        self.orchestrator.paused_stuck = False
        self.orchestrator.panel_alert = ""
        if not self.orchestrator.running:
            self.orchestrator.current_task = "starting"
            self.orchestrator.current_reason = "Inspecting live character state"
        if (
            self.orchestrator._status_task is None
            or self.orchestrator._status_task.done()
        ):
            self.orchestrator._status_task = asyncio.create_task(
                self.orchestrator._status_broadcast_loop()
            )
        if self._startup_task is not None and not self._startup_task.done():
            return
        self._startup_task = asyncio.create_task(self._startup_sequence())

    # ------------------------------------------------------------------
    # Incoming line / event processing
    # ------------------------------------------------------------------
    def process_parsed_event(self, evt: ParsedEvent) -> None:
        state = self.db.get_character_state()
        room_vnum = state.get("room_vnum")
        room_key = state.get("room_key")
        in_combat = bool(state.get("in_combat"))
        prev_hp = state.get("hp_cur")

        if evt.kind in ("prompt_standard", "prompt_combat"):
            self.combat.feed_line(evt.raw_ansi, is_prompt_hint=True)
            d = evt.data
            updates: dict[str, Any] = {
                "in_combat": 1 if d.get("in_combat") else 0,
                "last_prompt": evt.plain,
            }
            if d.get("hp_cur") is not None:
                updates["hp_cur"] = d["hp_cur"]
            if "hp_max" in d:
                updates["hp_max"] = d["hp_max"]
            if "resource_type" in d:
                if (
                    d["resource_type"] == "bp"
                    and not self.survival.uses_blood_points()
                    and d.get("res1_type")
                    and d.get("res1_type") != "bp"
                ):
                    updates["resource_type"] = d["res1_type"]
                    updates["resource_cur"] = d["mana_cur"]
                    updates["resource_max"] = d["mana_max"]
                else:
                    updates["resource_type"] = d["resource_type"]
                    updates["resource_cur"] = d["resource_cur"]
                    if "resource_max" in d:
                        updates["resource_max"] = d["resource_max"]
            if "bp_cur" in d and self.survival.uses_blood_points():
                updates["resource_type"] = "bp"
                updates["resource_cur"] = d["bp_cur"]
                if "bp_max" in d:
                    updates["resource_max"] = d["bp_max"]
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
                if new_vn < 1_000_000_000 and room_key:
                    m_rk_p = re.match(r"^(-?\d+)::", str(room_key))
                    if m_rk_p and int(m_rk_p.group(1)) != new_vn:
                        rm_res = self.db.resolve_room_for_vnum(new_vn)
                        if rm_res:
                            room_key = str(rm_res["room_key"])
                            updates["room_key"] = room_key
                            updates["room_title"] = rm_res.get("title")
                            updates["room_area"] = rm_res.get("area")
                        else:
                            room_area_cur = state.get("room_area") or "Unknown Area"
                            room_key = f"{new_vn}::Unknown::{room_area_cur}"
                            updates["room_key"] = room_key
                            updates["room_title"] = "Unknown"
            if d.get("hp_cur") is not None:
                self._incapacitated_paused = int(d["hp_cur"]) <= 0
            self.db.update_character_vitals(**updates)
            if "xp_needed" in d and state.get("level") is not None:
                self.db.upsert_level_xp_curve(
                    level=int(state["level"]),
                    xp_needed=int(d["xp_needed"]),
                    xp_cur_seen=d.get("xp_cur"),
                )

            if prev_hp is not None and d.get("in_combat") and d.get("hp_cur") is not None:
                loss = int(prev_hp) - int(d["hp_cur"])
                if loss > 0:
                    self.catalogue.record_hp_damage_tick(loss)
                hp_max_val = int(d.get("hp_max") or state.get("hp_max") or max(1, int(d["hp_cur"])))
                self.mapper.record_combat_damage_check(
                    room_key=room_key,
                    hp_before=int(prev_hp),
                    hp_after=int(d["hp_cur"]),
                    hp_max=hp_max_val,
                    died=(int(d["hp_cur"]) <= 0),
                )
            entry_ctx = self.db.get_kv("last_room_entry")
            if isinstance(entry_ctx, dict) and entry_ctx.get("round_open"):
                entry_ctx["round_open"] = False
                self.db.set_kv("last_room_entry", entry_ctx)
            if getattr(self, "integration", None) is not None:
                self.integration.emit(
                    "prompt_parsed",
                    {
                        "kind": evt.kind,
                        "room_vnum": d.get("room_vnum"),
                        "hp_cur": d.get("hp_cur"),
                        "hp_max": d.get("hp_max"),
                        "in_combat": bool(d.get("in_combat")),
                    },
                    source="parser",
                )
            return

        if evt.kind in ("level_up", "level_up_gains"):
            if self._pending_capture is not None:
                self.combat.mark_streamed_line(evt.raw_ansi)
            d = evt.data
            lvl_updates: dict[str, Any] = {}
            if evt.kind == "level_up":
                if d.get("level") is not None:
                    lvl_updates["level"] = int(d["level"])
                elif state.get("level") is not None:
                    lvl_updates["level"] = int(state["level"]) + 1
                self.db.set_kv("last_level_up_ts", self._clock())
                self.survival.clear_sleep_fever_block()
            for k in ("hp_max", "resource_type", "resource_max", "mv_max"):
                if k in d and d[k] is not None:
                    lvl_updates[k] = d[k]
            if d.get("practice_points") is not None:
                lvl_updates["practice_points"] = int(d["practice_points"])
            elif d.get("practices_gain"):
                lvl_updates["practice_points"] = int(state.get("practice_points") or 0) + int(d["practices_gain"])
            if d.get("train_points") is not None:
                lvl_updates["train_points"] = int(d["train_points"])
            elif d.get("trains_gain"):
                lvl_updates["train_points"] = int(state.get("train_points") or 0) + int(d["trains_gain"])
            if lvl_updates:
                self.db.update_character_vitals(**lvl_updates)
                if "level" in lvl_updates and getattr(self, "integration", None) is not None:
                    self.integration.emit(
                        "level_up",
                        {
                            "new_level": int(lvl_updates["level"]),
                            "previous_level": state.get("level"),
                            "via": evt.kind,
                        },
                        source="parser",
                    )
            return

        if evt.kind == "hunger":
            self.combat.hunger_pending = True
            logger.info("Hunger severity %s: %s", evt.data["severity"], evt.plain)
            return

        if evt.kind == "thirst":
            self.combat.thirst_pending = True
            logger.info("Thirst severity %s: %s", evt.data["severity"], evt.plain)
            return

        if evt.kind != "help_text":
            low_satiety = evt.plain.lower()
            satiety_matched = False
            if any(
                phrase in low_satiety
                for phrase in (
                    "too full to eat",
                    "no longer hungry",
                    "no longer feel hungry",
                    "you are not hungry",
                    "you aren't hungry",
                    "you are full",
                )
            ):
                self.combat.hunger_pending = False
                self.gate.clear_cooldown("survival:hunger_backoff")
                satiety_matched = True
            if any(
                phrase in low_satiety
                for phrase in (
                    "too full to drink",
                    "no longer thirsty",
                    "you are not thirsty",
                    "you aren't thirsty",
                    "your thirst is quenched",
                )
            ):
                self.combat.thirst_pending = False
                self.gate.clear_cooldown("survival:thirst_backoff")
                satiety_matched = True
            if satiety_matched and evt.kind == "unknown":
                return

        if evt.kind == "quest_announcement":
            qa_res = self.quests.observe_public_quest_announcement(
                raw_line=evt.plain,
                parsed=evt.data,
                clock_ts=float(self._wall_clock()) if self._wall_clock is not None else time.time(),
            )
            if getattr(self, "integration", None) is not None:
                self.integration.emit(
                    "quest_announcement_observed",
                    qa_res,
                    source="parser",
                )
            return

        if evt.kind in ("mob_tell", "mob_greeting"):
            ctx_tag = "quest_clerk" if CLERK_MOB_RE.search(evt.plain) else "general"
            record_npc_instruction_from_line(self.db, evt.plain, context=ctx_tag)

        if evt.kind == "command_failure":
            fix_res = self.lesson_engine.apply_fix(
                evt.plain,
                context={"room_key": room_key},
            )
            if getattr(self, "integration", None) is not None:
                if fix_res:
                    self.integration.emit(
                        "lesson_recorded",
                        {
                            "text": evt.plain,
                            "room_key": room_key,
                            "fix_action": fix_res.get("fix_action") if isinstance(fix_res, dict) else None,
                        },
                        source="parser",
                    )
                self.integration.emit(
                    "action_failed",
                    {
                        "task_key": "command",
                        "task_type": "command",
                        "reason": evt.plain,
                        "failure_text": evt.plain,
                    },
                    source="parser",
                )

        if evt.kind == "slist_entry":
            if evt.data.get("has_current") and hasattr(self, "skills"):
                try:
                    self.skills.ingest_character_slist_entries(
                        [
                            {
                                "type": evt.data.get("entry_type") or "Skill",
                                "level": evt.data.get("min_level") or 1,
                                "name": evt.data.get("name") or "",
                                "adept_pct": evt.data.get("max_pct") or evt.data.get("learned_pct") or 95,
                                "current_pct": evt.data.get("current_pct") or 0,
                                "min_pos": evt.data.get("min_pos"),
                                "required_style": evt.data.get("required_style"),
                                "has_current": True,
                            }
                        ]
                    )
                except Exception:
                    pass
            return

        if evt.kind in ("help_text", "command_output"):
            return

        if evt.kind in (
            "mob_presence",
            "mob_departure",
            "mob_greeting",
            "mob_tell",
            "room_ambient",
            "room_exits",
            "room_look",
            "spell_affect",
            "command_failure",
        ):
            self._feed_combat_line(
                evt.raw_ansi,
                suppress_unknown_log=(evt.kind in ("room_look", "spell_affect", "command_failure")),
            )
            return

        if evt.kind == "combat_death":
            self._feed_combat_line(evt.raw_ansi)
            self.survival.clear_sleep_fever_block()
            if getattr(self, "integration", None) is not None:
                self.integration.emit("death", {"room_key": room_key, "room_vnum": room_vnum}, source="parser")
            self.halt_with_alert(
                "PLAYER KILLED: bot stopped",
                reason="player_killed",
            )
            return

        if evt.kind.startswith("combat_"):
            self.db.log_combat_event(
                event_type=evt.kind.replace("combat_", ""),
                message_plain=evt.plain,
                actor=evt.data.get("attacker") or evt.data.get("mob"),
                target=evt.data.get("target") or evt.data.get("corpse_of"),
                verb=evt.data.get("verb") or evt.data.get("action"),
                room_vnum=room_vnum,
            )
            self._feed_combat_line(evt.raw_ansi)
            return

        if evt.kind == "unknown":
            low = evt.plain.lower()
            if "you have been killed" in low:
                self._feed_combat_line(evt.raw_ansi)
                self.survival.clear_sleep_fever_block()
                if getattr(self, "integration", None) is not None:
                    self.integration.emit("death", {"room_key": room_key, "room_vnum": room_vnum}, source="parser")
                self.halt_with_alert(
                    "PLAYER KILLED: bot stopped",
                    reason="player_killed",
                )
                return
            if _is_private_chat_line(evt.plain):
                return
            secrets = self._get_active_secrets()
            safe_plain = scrub_log_text(evt.plain, extra_secrets=secrets)
            safe_raw = scrub_log_text(evt.raw_ansi, extra_secrets=secrets)
            if self.combat.active_fight is not None:
                self._feed_combat_line(safe_raw)
                return
            if self.combat._inspect_buff_and_debuff_line(evt.plain) is not None:
                return
            before_unknown = self.db.get_unknown_lines_distinct_count(unresolved_only=True)
            self.db.log_unknown_line(
                raw_ansi=safe_raw,
                plain_text=safe_plain,
                context_mode=self.parser.mode,
                room_vnum=room_vnum,
                in_combat=in_combat,
            )
            after_unknown = self.db.get_unknown_lines_distinct_count(unresolved_only=True)
            if after_unknown > before_unknown and safe_plain.strip():
                logger.info(
                    "[LEARN] new unknown_format (distinct=%d): %s",
                    after_unknown,
                    safe_plain.strip()[:140],
                )

    def _feed_combat_line(self, raw_ansi: str, *, suppress_unknown_log: bool = False) -> None:
        if suppress_unknown_log:
            self.combat.feed_line(raw_ansi, suppress_unknown_log=True)
        else:
            self.combat.feed_line(raw_ansi)
        if self._pending_capture is not None:
            self.combat.mark_streamed_line(raw_ansi)

    def _flush_passive_help_lines(self) -> None:
        """Persist and index any completed passively observed boxed help block without polluting unknown_lines."""
        buf = list(self._passive_help_lines)
        self._passive_help_lines.clear()
        if not buf:
            return
        raw_block = "\n".join(buf).strip()
        if not raw_block:
            return
        topic: Optional[str] = None
        for ln in buf:
            m_box = re.search(r"-=\s*([A-Za-z0-9' _\-]+?)\s*=-", ln)
            if m_box:
                topic = m_box.group(1).strip().upper()
                break
            m_chr = re.search(
                r"The\s+Chronicles\s+of\s+the\s+DoD(?:\.\.\.|\s{2,})\s*(.+?)\s*(?:\||$)",
                ln,
                re.IGNORECASE,
            )
            if m_chr and m_chr.group(1).strip():
                topic = m_chr.group(1).strip().upper()
                break
        if not topic:
            return
        unboxed = normalize_boxed_help_text(raw_block)
        if not unboxed.strip():
            return
        try:
            self.db.upsert_help_topic(
                primary_keyword=topic,
                min_level=0,
                aliases=[topic],
                keywords_raw=topic,
                body_raw_ansi=raw_block,
                body_plain=unboxed,
            )
            if hasattr(self, "world_intel") and self.world_intel is not None:
                self.world_intel.extract_help_entry(topic)
            if hasattr(self, "knowledge") and self.knowledge is not None:
                self.knowledge.extract_help_topic(
                    {
                        "primary_keyword": topic,
                        "body_raw_ansi": raw_block,
                        "body_plain": unboxed,
                    }
                )
        except Exception:
            logger.debug("Failed to persist passive help topic %s", topic, exc_info=True)

    def _is_npc_tell_speaker(self, sender: str, full_line: str) -> bool:
        """Return True ONLY when *sender* is reliably identified as an NPC/mob rather than a player."""
        s_low = str(sender or "").strip().lower()
        if not s_low or s_low == "zeus":
            return False
        if s_low in KNOWN_PLAYER_NAMES or s_low in {p.lower() for p in self.online_players}:
            return False
        if s_low in _KNOWN_NPC_TELL_NAMES:
            return True
        if CLERK_MOB_RE.search(full_line) or EXCLUDED_NPC_ROLE_RE.search(full_line):
            return True
        try:
            row_shop = self.db.conn.execute(
                "SELECT 1 FROM shops WHERE LOWER(shopkeeper) = ? OR LOWER(shopkeeper) LIKE ? LIMIT 1",
                (s_low, f"%{s_low}%"),
            ).fetchone()
            if row_shop:
                return True
            row_qg = self.db.conn.execute(
                "SELECT 1 FROM quest_givers WHERE LOWER(mob_name) = ? OR LOWER(mob_name) LIKE ? LIMIT 1",
                (s_low, f"%{s_low}%"),
            ).fetchone()
            if row_qg:
                return True
            row_kn = self.db.conn.execute(
                "SELECT 1 FROM knat_entities WHERE LOWER(name) = ? OR LOWER(name) LIKE ? LIMIT 1",
                (s_low, f"%{s_low}%"),
            ).fetchone()
            if row_kn:
                return True
            st = self.db.get_character_state()
            rkey = st.get("room_key")
            if rkey:
                rrow = self.db.conn.execute(
                    "SELECT mobs_seen FROM rooms WHERE room_key = ? LIMIT 1",
                    (rkey,),
                ).fetchone()
                if rrow and rrow["mobs_seen"]:
                    for m_nm in json.loads(rrow["mobs_seen"]):
                        m_low = str(m_nm or "").strip().lower()
                        if m_low and not is_non_mob_entity(m_low) and (
                            m_low == s_low or re.search(rf"\b{re.escape(s_low)}\b", m_low)
                        ):
                            return True
            if not is_non_mob_entity(sender):
                row_mob = self.db.conn.execute(
                    "SELECT name FROM mobs WHERE LOWER(name) = ? OR LOWER(name) LIKE ? LIMIT 1",
                    (s_low, f"%{s_low}%"),
                ).fetchone()
                if row_mob and not is_non_mob_entity(row_mob["name"]):
                    return True
        except Exception:
            pass
        return False

    def _should_defer_ambient_capture_prompt(self, cap: _PendingCapture, now_ts: float) -> bool:
        if cap.ambient_prompts_ignored >= 3:
            return False
        cmd_raw = (cap.command or "").strip().lower()
        cmd_tok = cmd_raw.split()[0] if cmd_raw else ""
        if cmd_tok not in _ROOM_OR_INFO_CAPTURE_CMDS:
            return False
        idle_sec = (
            self.capture_idle_timeout
            if self.login.is_logged_in
            else min(self.capture_idle_timeout, 2.5)
        )
        grace_limit = min(1.5, max(0.05, float(idle_sec) * 0.5))
        if (now_ts - cap.send_ts) >= grace_limit:
            return False
        plain_lines = [strip_ansi(l).strip() for l in cap.lines if strip_ansi(l).strip()]
        if not plain_lines:
            return False
        return all(bool(_UNSOLICITED_CAPTURE_NOISE_RE.match(line)) for line in plain_lines)

    def on_incoming_line(
        self,
        raw_ansi: str,
        plain: str,
        is_prompt_hint: bool = False,
        *,
        _reentrant_split: bool = False,
    ) -> None:
        self._last_activity_ts = self._clock()
        secrets = self._get_active_secrets()
        safe_raw_in = redact_secrets(raw_ansi, secrets) if secrets else raw_ansi
        safe_plain_in = redact_secrets(plain or raw_ansi, secrets) if secrets else (plain or raw_ansi)
        _, scrubbed_raw = scrub_sensitive_incoming_line(safe_raw_in)
        _, scrubbed_plain = scrub_sensitive_incoming_line(safe_plain_in)
        clean_plain = strip_ansi(scrubbed_plain)
        stripped_in = clean_plain.strip()

        # Reassemble wrapped 80-col `<BOTF|...` / `[BOT|...` prompt continuations (e.g. `Opp:nasty \nwounds>`).
        if self._wrapped_prompt_buf is not None:
            if stripped_in and not (stripped_in.startswith("<BOTF|") or stripped_in.startswith("[BOT|")) and (
                ">" in stripped_in or "]" in stripped_in
            ):
                joined_plain = f"{self._wrapped_prompt_buf} {stripped_in}"
                joined_raw = f"{self._wrapped_prompt_raw_buf or self._wrapped_prompt_buf} {scrubbed_raw}"
                self._wrapped_prompt_buf = None
                self._wrapped_prompt_raw_buf = None
                if self._capture_recorder is not None and not _reentrant_split:
                    try:
                        self._capture_recorder.record_line_event(
                            db=self.db,
                            raw_ansi=scrubbed_raw,
                            plain_text=clean_plain,
                            is_prompt_hint=False,
                            parsed_kind="partial_prompt_continuation",
                            pre_state=None,
                            pre_room=None,
                        )
                    except Exception:
                        pass
                self.on_incoming_line(joined_raw, joined_plain, is_prompt_hint=is_prompt_hint, _reentrant_split=True)
                return
            self._wrapped_prompt_buf = None
            self._wrapped_prompt_raw_buf = None

        _incomplete_botf = (
            bool(stripped_in)
            and stripped_in.startswith("<BOTF|")
            and not BOT_FPROMPT_RE.match(stripped_in)
            and split_fused_prompt_line(clean_plain)[1] is None
        )
        _incomplete_bot = (
            bool(stripped_in)
            and stripped_in.startswith("[BOT|")
            and not BOT_PROMPT_RE.match(stripped_in)
            and split_fused_prompt_line(clean_plain)[1] is None
        )
        if _incomplete_botf or _incomplete_bot:
            self._wrapped_prompt_buf = clean_plain.rstrip()
            self._wrapped_prompt_raw_buf = scrubbed_raw.rstrip()
            if self._capture_recorder is not None and not _reentrant_split:
                try:
                    self._capture_recorder.record_line_event(
                        db=self.db,
                        raw_ansi=scrubbed_raw,
                        plain_text=clean_plain,
                        is_prompt_hint=False,
                        parsed_kind="partial_prompt_head",
                        pre_state=None,
                        pre_room=None,
                    )
                except Exception:
                    pass
            return

        # Split `<prompt>trailing_text` when prompt lacked a trailing newline before the next line.
        fused_prompt, fused_tail = split_fused_prompt_line(clean_plain)
        if fused_tail is not None and fused_prompt:
            if self._capture_recorder is not None and not _reentrant_split:
                try:
                    self._capture_recorder.record_line_event(
                        db=self.db,
                        raw_ansi=scrubbed_raw,
                        plain_text=clean_plain,
                        is_prompt_hint=is_prompt_hint,
                        parsed_kind="fused_prompt_raw",
                        pre_state=None,
                        pre_room=None,
                    )
                except Exception:
                    pass
            self.on_incoming_line(fused_prompt, fused_prompt, is_prompt_hint=True, _reentrant_split=True)
            self.on_incoming_line(fused_tail, fused_tail, is_prompt_hint=False, _reentrant_split=True)
            return

        creation_mode = bool(self._char_creation_handler is not None and not self.login.is_logged_in)
        _passive_output_recognized = False
        if stripped_in and not creation_mode:
            self.last_raw_lines.append(stripped_in)
            m_who = _WHO_ENTRY_RE.match(stripped_in)
            if m_who:
                if m_who.group(1):
                    self.online_players.add(m_who.group(1).strip())
                if m_who.group(2):
                    self.online_players.add(m_who.group(2).strip())

            # Passively capture `practice` output blocks whenever emitted.
            if _PRAC_SECTION_RE.match(stripped_in):
                self._in_passive_prac = True
                self._passive_prac_lines.append(stripped_in)
                _passive_output_recognized = True
            elif self._in_passive_prac:
                self._passive_prac_lines.append(stripped_in)
                _passive_output_recognized = True
                if "practice sessions left" in stripped_in.lower():
                    self._in_passive_prac = False
                    cap_is_prac = (
                        self._pending_capture is not None
                        and self._pending_capture.command.strip().lower().startswith("prac")
                    )
                    try:
                        self.skills.parse_practice_output(
                            self._passive_prac_lines,
                            authoritative=cap_is_prac,
                        )
                        if getattr(self, "integration", None) is not None:
                            self.integration.emit("practice_synced", {"authoritative": cap_is_prac}, source="parser")
                    except Exception:
                        pass
                    self._passive_prac_lines = []
                elif len(self._passive_prac_lines) > 80:
                    self._in_passive_prac = False
                    self._passive_prac_lines = []

            if "you'll have to practice it on your own" in stripped_in.lower() or "taught you everything i can" in stripped_in.lower():
                _passive_output_recognized = True
                if hasattr(self, "skills"):
                    try:
                        self.skills.note_trainer_cap_line(stripped_in)
                    except Exception:
                        pass

            m_tell = _TELL_STOP_RE.match(stripped_in)
            if m_tell:
                sender = m_tell.group(1).strip()
                cap_cmd_low = (
                    self._pending_capture.command.strip().lower()
                    if self._pending_capture is not None
                    else ""
                )
                if (
                    not (cap_cmd_low == "help" or cap_cmd_low.startswith("help "))
                    and not self._is_npc_tell_speaker(sender, stripped_in)
                ):
                    self.halt_with_alert(
                        f"MESSAGE from {sender}: bot stopped",
                        reason=f"tell_from:{sender}",
                    )
                    return
            cap_low_pre = (
                self._pending_capture.command.lower()
                if self._pending_capture is not None
                else ""
            )
            low_clean = stripped_in.lower()
            is_help_capture = cap_low_pre == "help" or cap_low_pre.startswith("help ")
            if (not _is_private_chat_line(clean_plain)) and (not is_help_capture):
                if (
                    cap_low_pre == "score"
                    or low_clean.startswith("score for ")
                    or low_clean
                    in (
                        "you are standing.",
                        "you are resting.",
                        "you are sleeping.",
                        "you are sitting.",
                    )
                    or bool(_SCORE_LINE_TRIGGER_RE.search(clean_plain))
                ):
                    self.supplies.parse_score_stats([clean_plain])
                    _passive_output_recognized = True
                elif low_clean in (
                    "you stand up.",
                    "you gather yourself and stand up.",
                    "you wake and stand up.",
                    "you wake, and stand up.",
                    "you stop resting, and stand up.",
                    "you stop sitting, and stand up.",
                    "you stop sleeping, and stand up.",
                    "you are already standing.",
                ):
                    self.db.update_character_vitals(position="standing")
                    _passive_output_recognized = True
                elif low_clean in (
                    "you sit down and rest.",
                    "you sit down and rest your tired bones.",
                    "you rest your tired bones.",
                    "you stop sleeping, and rest.",
                    "you wake and sit up.",
                    "you are already resting.",
                    "you sprawl out haphazardly.",
                ):
                    self.db.update_character_vitals(position="resting")
                    _passive_output_recognized = True
                elif low_clean in (
                    "you go to sleep.",
                    "you lie down and sleep.",
                    "you drift off to sleep.",
                    "you are already sleeping.",
                ) or low_clean.startswith("in your dreams"):
                    self.db.update_character_vitals(position="sleeping")
                    _passive_output_recognized = True
                elif low_clean in (
                    "you sit down.",
                    "you are already sitting.",
                ):
                    self.db.update_character_vitals(position="sitting")
                    _passive_output_recognized = True
                elif (
                    low_clean.startswith("nah... you feel too relaxed")
                    or "you're too relaxed" in low_clean
                    or "you feel too relaxed" in low_clean
                    or "too relaxed to cast" in low_clean
                    or "you must be standing" in low_clean
                    or "better stand up" in low_clean
                ):
                    cur_pos_pre = str(
                        self.db.get_character_state().get("position") or ""
                    ).strip().lower()
                    if cur_pos_pre in ("", "standing"):
                        self.db.update_character_vitals(position="resting")
                    _passive_output_recognized = True
                now_in_wall = float(self._wall_clock()) if self._wall_clock is not None else time.time()
                if SLEEP_FEVER_RE.search(stripped_in):
                    self.db.set_kv("sleep_blocked_by_fever", True)
                    self.db.set_kv("sleep_blocked_by_fever_until", now_in_wall + FEVER_TTL_SEC)
                if SLEEP_HAZARD_RE.search(stripped_in):
                    self.db.set_kv("sleep_hazard_pending_wake", True)
                if LIGHT_OUT_RE.search(stripped_in):
                    self.db.set_kv("light_needed", True)
                    self.db.set_kv("light_out_pending", True)
                if HALLUC_RE.search(stripped_in):
                    self.db.set_kv("hallucinating_until_utc", now_in_wall + 600.0)
                    _passive_output_recognized = True
                if "race trouble" in low_clean or "unwelcome to your race" in low_clean:
                    self.db.set_kv("race_trouble_active", True)
                    self.db.set_kv("race_trouble_until", now_in_wall + 900.0)
                if re.search(
                    r"\b(?:leav(?:es|ing)\s+you\s+stunned|you\s+are\s+stunned|too\s+stunned\s+to\s+(?:move|do\s+that)|knocked\s+off\s+your\s+feet|you\s+are\s+dazed)\b",
                    stripped_in,
                    re.IGNORECASE,
                ):
                    self.db.set_kv("stun_hold_until_utc", now_in_wall + STUN_HOLD_SEC)
                    _passive_output_recognized = True
        self.gate.inspect_incoming_line(clean_plain)

        idle_info = None if creation_mode else self.orchestrator.handle_hallucination_or_idle_text(clean_plain)
        if idle_info and idle_info.get("kind") == "idle_kick":
            self.login.quit_requested = False
            self.login.on_mud_disconnected("idle_kick")

        pager_hit = is_pager_prompt(clean_plain)
        is_explicit_login_line = bool(
            NAME_PROMPT_RE.search(clean_plain)
            or PASSWORD_PROMPT_RE.match(clean_plain.strip())
            or PRESS_ENTER_RE.search(clean_plain)
            or FADING_WORLD_RE.search(clean_plain)
        )
        prompt_evt = None if (pager_hit or is_explicit_login_line) else self.parser.try_parse_prompt(clean_plain, scrubbed_raw)
        in_passive_help_ctx = (self.parser.mode == "help_text") or is_boxed_help_line(clean_plain)
        unrecognised_prompt = (
            (not creation_mode)
            and (not pager_hit)
            and (not is_explicit_login_line)
            and (not in_passive_help_ctx)
            and (prompt_evt is None)
            and looks_like_prompt(clean_plain)
        )
        is_prompt = (not pager_hit) and (not is_explicit_login_line) and (prompt_evt is not None or (is_prompt_hint and not unrecognised_prompt))

        if prompt_evt is not None:
            self.last_recognised_prompt = prompt_evt.plain
            self.consecutive_capture_timeouts = 0
            if self.panel_alert == "PROMPT FORMAT NOT RECOGNISED":
                self.panel_alert = ""
                self.orchestrator.panel_alert = ""

        if unrecognised_prompt:
            prompt_key = clean_plain.strip()
            if _is_private_chat_line(prompt_key):
                return
            secrets = self._get_active_secrets()
            safe_prompt = scrub_log_text(prompt_key, extra_secrets=secrets)
            safe_prompt_raw = scrub_log_text(scrubbed_raw, extra_secrets=secrets)
            st_cur = self.db.get_character_state()
            if safe_prompt not in self._seen_unrecognised_prompts:
                self._seen_unrecognised_prompts.add(safe_prompt)
                before_unknown = self.db.get_unknown_lines_distinct_count(unresolved_only=True)
                self.db.log_unknown_line(
                    raw_ansi=safe_prompt_raw,
                    plain_text=safe_prompt,
                    context_mode="unrecognised_prompt",
                    room_vnum=st_cur.get("room_vnum"),
                    in_combat=bool(st_cur.get("in_combat")),
                )
                after_unknown = self.db.get_unknown_lines_distinct_count(unresolved_only=True)
                if after_unknown > before_unknown and safe_prompt:
                    logger.info(
                        "[LEARN] new unknown_prompt (distinct=%d): %s",
                        after_unknown,
                        safe_prompt[:140],
                    )
            self.panel_alert = "PROMPT FORMAT NOT RECOGNISED"
            self.orchestrator.panel_alert = self.panel_alert
            self.lesson_engine.apply_fix(
                "PROMPT FORMAT NOT RECOGNISED",
                context={"prompt": prompt_key},
            )
            if self._pending_capture is not None:
                self._pending_capture.done.set()
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self.orchestrator.push_status_now())
            except RuntimeError:
                pass
            return

        if creation_mode:
            if self._pending_capture is not None:
                now_in = self._clock()
                if self._pending_capture.first_reply_ts is None:
                    self._pending_capture.first_reply_ts = now_in
                self._pending_capture.last_activity_ts = now_in
                self._pending_capture.activity.set()
                if prompt_evt is not None:
                    self._pending_capture.done.set()
                else:
                    self._pending_capture.lines.append(scrubbed_raw)
            if prompt_evt is not None or HILOREX_NEW_CHAR_RE.search(clean_plain):
                self._enqueue_login_line(clean_plain)
            try:
                done_hint = bool(
                    self._char_creation_handler(
                        scrubbed_raw, clean_plain, is_prompt=(prompt_evt is not None)
                    )
                )
            except Exception as exc:
                done_hint = False
                logger.warning("Character creation line handler error: %s", exc)
            if done_hint and self._pending_capture is not None:
                self._pending_capture.done.set()
            if self._capture_recorder is not None and not _reentrant_split:
                try:
                    self._capture_recorder.record_line_event(
                        db=self.db,
                        raw_ansi=scrubbed_raw,
                        plain_text=clean_plain,
                        is_prompt_hint=(prompt_evt is not None),
                        parsed_kind="creation_stream",
                        pre_state=None,
                        pre_room=None,
                    )
                except Exception:
                    pass
            if getattr(self, "live_intel", None) is not None:
                try:
                    self.live_intel.observe_processed_line(clean_plain, parsed_kind="creation_stream")
                except Exception:
                    pass
            if prompt_evt is None:
                return

        if self._pending_capture is not None:
            now_in = self._clock()
            if self._pending_capture.first_reply_ts is None:
                self._pending_capture.first_reply_ts = now_in
            self._pending_capture.last_activity_ts = now_in
            self._pending_capture.activity.set()
            if pager_hit:
                if (
                    self.login.is_logged_in
                    and not self.kill_switch_active
                    and self._pending_capture.pager_advances < 1000
                ):
                    self._pending_capture.pager_advances += 1
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(self._send_pager_advance())
                    except RuntimeError:
                        pass
            elif is_prompt:
                if self._should_defer_ambient_capture_prompt(self._pending_capture, now_in):
                    self._pending_capture.ambient_prompts_ignored += 1
                else:
                    self._pending_capture.done.set()
            elif (not self.login.is_logged_in) and (is_explicit_login_line or bool(UNKNOWN_LOGIN_SCREEN_RE.search(clean_plain))):
                self._pending_capture.lines.append(scrubbed_raw)
                self._pending_capture.done.set()
            else:
                self._pending_capture.lines.append(scrubbed_raw)

        if pager_hit and self.login.is_logged_in:
            return

        # Handle existing-character login flow if active or login prompt observed
        pre_prompt_unknown_login = (
            not self.login._world_prompt_seen and bool(UNKNOWN_LOGIN_SCREEN_RE.search(clean_plain))
        )
        pending_hilorex_reply = bool(
            self.login.is_logged_in
            and not self.login.hilorex_answered
            and HILOREX_NEW_CHAR_RE.search(clean_plain)
        )
        is_login_trigger = (
            not self.login.is_logged_in
            or bool(NAME_PROMPT_RE.search(clean_plain))
            or bool(PASSWORD_PROMPT_RE.match(clean_plain.strip()))
            or bool(PRESS_ENTER_RE.search(clean_plain))
            or bool(FADING_WORLD_RE.search(clean_plain))
            or pre_prompt_unknown_login
            or pending_hilorex_reply
        )
        if is_login_trigger:
            if self._pending_capture is not None and (
                NAME_PROMPT_RE.search(clean_plain)
                or PASSWORD_PROMPT_RE.match(clean_plain.strip())
                or PRESS_ENTER_RE.search(clean_plain)
                or FADING_WORLD_RE.search(clean_plain)
                or UNKNOWN_LOGIN_SCREEN_RE.search(clean_plain)
            ):
                self._pending_capture.done.set()
            self._enqueue_login_line(clean_plain)
            if not is_prompt and not pending_hilorex_reply:
                if self._capture_recorder is not None and not _reentrant_split:
                    try:
                        self._capture_recorder.record_line_event(
                            db=self.db,
                            raw_ansi=scrubbed_raw,
                            plain_text=clean_plain,
                            is_prompt_hint=False,
                            parsed_kind="login_stream",
                            pre_state=None,
                            pre_room=None,
                        )
                    except Exception:
                        pass
                if getattr(self, "live_intel", None) is not None:
                    try:
                        self.live_intel.observe_processed_line(clean_plain, parsed_kind="login_stream")
                    except Exception:
                        pass
                return

        capture_cmd_low = (
            self._pending_capture.command.strip().lower()
            if self._pending_capture is not None
            else ""
        )
        _structured_query_cmds = (
            "score",
            "who",
            "areas",
            "deities",
            "quests",
            "quest",
            "equipment",
            "inventory",
            "practice",
            "where",
            "list",
            "lore",
            "worth",
            "commands",
            "socials",
            "compare",
        )
        is_help_capture = bool(
            capture_cmd_low and (capture_cmd_low == "help" or capture_cmd_low.startswith("help "))
        )
        is_query_capture = bool(
            capture_cmd_low
            and (
                capture_cmd_low in _structured_query_cmds
                or capture_cmd_low.startswith(tuple(f"{c} " for c in _structured_query_cmds))
            )
        )
        pre_cap_state = None
        pre_cap_room = None
        if self._capture_recorder is not None:
            try:
                pre_cap_state, pre_cap_room = self._capture_recorder.snapshot_state(self.db)
            except Exception:
                pre_cap_state, pre_cap_room = None, None
        events = self.parser.feed_line(scrubbed_raw, is_prompt_hint=is_prompt)
        last_kind: Optional[str] = None
        for evt in events:
            if is_help_capture and evt.kind not in (
                "prompt_standard",
                "prompt_combat",
            ):
                evt.kind = "help_text"
            elif evt.kind == "quest_announcement":
                pass
            elif is_query_capture:
                if evt.kind == "unknown":
                    evt.kind = "command_output"
                elif evt.kind.startswith("combat_"):
                    st_q = self.db.get_character_state()
                    if not (bool(st_q.get("in_combat")) or self.combat.active_fight is not None):
                        evt.kind = "command_output"
            elif evt.kind == "unknown" and capture_cmd_low:
                if (
                    capture_cmd_low in ("look", "l")
                    or capture_cmd_low.startswith("look ")
                    or capture_cmd_low in DIRECTION_COMMANDS
                ):
                    evt.kind = "room_look"
                elif capture_cmd_low in ("affected", "affects", "affect", "af") or capture_cmd_low.startswith(
                    ("affected ", "affects ", "affect ", "af ", "cast ", "c ")
                ):
                    evt.kind = "spell_affect"
                elif capture_cmd_low.startswith("consider "):
                    evt.kind = "command_output"
                elif (
                    capture_cmd_low in (
                        "eat", "drink", "quaff", "recite", "hold", "wear", "wield",
                        "put", "get", "open", "unlock", "buy", "sell", "practice",
                        "prac", "train", "wake", "stand", "rest", "sleep", "myrlith",
                        "flee", "recall", "tell",
                    )
                    or capture_cmd_low.startswith((
                        "eat ", "drink ", "quaff ", "recite ", "hold ", "wear ", "wield ",
                        "put ", "get ", "open ", "unlock ", "buy ", "sell ", "practice ",
                        "prac ", "train ", "tell ",
                    ))
                ):
                    evt.kind = "command_output"
            elif evt.kind == "unknown" and _passive_output_recognized:
                evt.kind = "command_output"
            if evt.kind == "help_text" and not is_help_capture:
                self._passive_help_lines.append(evt.plain)
                if len(self._passive_help_lines) > 400:
                    self._flush_passive_help_lines()
            elif self._passive_help_lines and (
                self.parser.mode != "help_text"
                or evt.kind in ("prompt_standard", "prompt_combat")
            ):
                self._flush_passive_help_lines()
            self.db.log_raw_line(scrubbed_raw, evt.plain, is_prompt, evt.kind)
            self.process_parsed_event(evt)
            last_kind = evt.kind
        if self._passive_help_lines and self.parser.mode != "help_text":
            self._flush_passive_help_lines()
        if self._capture_recorder is not None and not _reentrant_split:
            try:
                self._capture_recorder.record_line_event(
                    db=self.db,
                    raw_ansi=scrubbed_raw,
                    plain_text=clean_plain,
                    is_prompt_hint=is_prompt,
                    parsed_kind=last_kind,
                    pre_state=pre_cap_state,
                    pre_room=pre_cap_room,
                )
            except Exception:
                pass
        if getattr(self, "live_intel", None) is not None:
            try:
                self.live_intel.observe_processed_line(clean_plain, parsed_kind=last_kind)
            except Exception:
                pass

    async def _drain_login_queue(self) -> None:
        async with self._login_lock:
            while self._login_queue:
                line = self._login_queue.popleft()
                try:
                    await self.login.process_line(line)
                except Exception as exc:
                    logger.warning("Serialized login line error: %s", exc)

    def _enqueue_login_line(self, line: str) -> None:
        self._login_queue.append(line)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._login_worker_task is None or self._login_worker_task.done():
            self._login_worker_task = loop.create_task(self._drain_login_queue())

    async def _handle_bridge_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type")
        if msg_type == "hello":
            if self._dev_research_telnet is not None or self.runtime_phase == "dev_research":
                await self.activate_mudlet_gameplay_mode(reason="mudlet_bridge_hello")
            enabled = bool(msg.get("enabled", False))
            ks = bool(msg.get("kill_switch", False))
            self._mudlet_enabled_flag = enabled
            self._mudlet_bridge_version = (
                str(msg.get("bridge_version")) if msg.get("bridge_version") is not None else None
            )
            if "supports_verify_mode" in msg:
                self._mudlet_supports_verify_mode = bool(msg.get("supports_verify_mode"))
            else:
                self._mudlet_supports_verify_mode = False
            self._user_botstop_tripped = ks
            if isinstance(msg.get("existing_mudlet_rooms"), dict):
                self.mapper.map_builder.register_existing_mudlet_rooms(
                    msg["existing_mudlet_rooms"]
                )
            self.kill_switch_active = (not enabled) or ks
            self.ensure_live_capture_started(
                label="live_mudlet_bridge",
                source=f"mudlet_{self.active_transport_mode()}",
            )
            self.orchestrator.start_background_tasks()
            await self.orchestrator.push_status_now()
            asyncio.create_task(self.mapper.sync_full_map_to_mudlet())
            if not self.kill_switch_active:
                self.start_autonomous_if_ready()
        elif msg_type == "map_sync":
            if isinstance(msg.get("existing_mudlet_rooms"), dict):
                self.mapper.map_builder.register_existing_mudlet_rooms(
                    msg["existing_mudlet_rooms"]
                )
            asyncio.create_task(self.mapper.sync_full_map_to_mudlet())
        elif msg_type == "control":
            action = msg.get("action")
            if action == "botstop":
                reason = str(msg.get("reason") or "#botstop")
                explicit_stop = bool(msg.get("explicit_stop", False))
                is_idle_handshake_stop = (
                    not explicit_stop
                    and reason in (
                        "Waiting for #botstart",
                        "Connected via Mudlet HTTP bridge (waiting for #botstart)",
                    )
                )
                self._mudlet_enabled_flag = False
                if not is_idle_handshake_stop:
                    self._user_botstop_tripped = True
                self.engage_botstop(reason)
                await self.orchestrator.push_status_now()
            elif action == "botstart":
                if getattr(self, "verifier", None) is not None and self.verifier.is_running():
                    self.verifier.request_stop("switched_to_botstart")
                self._user_botstop_tripped = False
                self._mudlet_enabled_flag = True
                self.kill_switch_active = False
                self.db.set_kv("kill_switch_active", False)
                self.start_autonomous_if_ready()
                await self.orchestrator.push_status_now()
            elif action == "botverify":
                if self._user_botstop_tripped:
                    await self.orchestrator.push_status_now()
                elif getattr(self, "verifier", None) is not None:
                    self.verifier.start_run(resume=True)
                    await self.orchestrator.push_status_now()
            elif action == "botstatus":
                await self.orchestrator.push_status_now()
            elif action == "botwhy":
                await self._write_json(
                    {
                        "type": "why",
                        "action": "botwhy",
                        **self.supervisor.get_why_payload(10),
                    }
                )
            elif action == "restore_prompt":
                await self.prompt_manager.restore_prompts()
            elif action == "mapsync":
                asyncio.create_task(self.mapper.sync_full_map_to_mudlet())
            elif action == "ping":
                await self._write_json({"type": "control", "action": "pong", "ts": time.time()})
            elif action == "pong":
                self._last_pong_rx_ts = self._clock()
        elif msg_type == "mud_event":
            ev_name = msg.get("event")
            if ev_name in ("disconnected", "unexpected_disconnect"):
                if getattr(self, "combat", None) is not None and self.combat.active_fight is not None:
                    self.combat.finalize_interrupted(f"mud_event:{ev_name}")
                if ev_name == "unexpected_disconnect":
                    self.login.quit_requested = False
                self.login.on_mud_disconnected(ev_name)
                if getattr(self, "integration", None) is not None:
                    self.integration.emit("disconnected", {"reason": ev_name}, source="bridge")
                await self.orchestrator.push_status_now()
            elif ev_name == "reconnect_exhausted":
                self.login.on_reconnect_exhausted(
                    str(msg.get("reason") or "max_reconnect_attempts_exceeded")
                )
                self.learning.write_watchdog_report(
                    "reconnect_exhausted",
                    "Mudlet exhausted 5 reconnect attempts with increasing backoff.",
                )
                await self.orchestrator.push_status_now()
            elif ev_name == "reconnected":
                self.login.on_mud_reconnected()
                if not self.kill_switch_active:
                    asyncio.create_task(self._reconnect_and_sync_affects())
                await self.orchestrator.push_status_now()
        elif msg_type == "line":
            self.on_incoming_line(
                str(msg.get("raw_ansi", msg.get("plain", ""))),
                str(msg.get("plain", "")),
                bool(msg.get("is_prompt", False)),
            )

    def _is_bridge_token_valid(self, presented: Optional[str]) -> bool:
        if not self._bridge_token:
            return True
        if not presented:
            return False
        return hmac.compare_digest(str(presented), self._bridge_token)

    @staticmethod
    def _extract_http_token(headers: dict[str, str], body_obj: Any = None) -> Optional[str]:
        auth_hdr = str(headers.get("authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            return auth_hdr[7:].strip()
        x_tok = str(headers.get("x-bridge-token") or "").strip()
        if x_tok:
            return x_tok
        if isinstance(body_obj, dict):
            tok = body_obj.get("token")
            if isinstance(tok, str) and tok:
                return tok
        return None

    def _is_http_session_token_valid(self, headers: dict[str, str], body_obj: Any = None) -> bool:
        if not self._http_session_token:
            return False
        hdr_tok = str(headers.get("x-session-token") or "").strip()
        if hdr_tok and hmac.compare_digest(hdr_tok, self._http_session_token):
            return True
        if isinstance(body_obj, dict):
            body_st = body_obj.get("session_token")
            if isinstance(body_st, str) and body_st and hmac.compare_digest(body_st, self._http_session_token):
                return True
        return False

    async def _close_superseded_luasocket_writer(self) -> None:
        old = self.writer
        if old is None:
            return
        self.writer = None
        try:
            old.close()
            await old.wait_closed()
        except Exception:
            pass

    @staticmethod
    async def _write_http_json(
        writer: asyncio.StreamWriter, status_code: int, payload: dict[str, Any]
    ) -> None:
        reasons = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            409: "Conflict",
        }
        reason = reasons.get(status_code, "Error")
        body = json.dumps(payload).encode("utf-8")
        headers = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        writer.write(headers + body)
        await writer.drain()

    async def _handle_http_client(
        self,
        first_line: bytes,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            req_line = first_line.decode("utf-8", errors="replace").strip()
            parts = req_line.split()
            if len(parts) < 2:
                await self._write_http_json(writer, 400, {"ok": False, "error": "malformed_request_line"})
                return
            method = parts[0].upper()
            parsed = urlsplit(parts[1])
            path = parsed.path
            query = parse_qs(parsed.query)

            headers: dict[str, str] = {}
            while True:
                hline = await reader.readline()
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                decoded = hline.decode("utf-8", errors="replace").strip()
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_len = 0
            if "content-length" in headers:
                try:
                    content_len = max(0, int(headers["content-length"]))
                except ValueError:
                    content_len = 0

            raw_body = b""
            if content_len > 0:
                raw_body = await reader.readexactly(content_len)

            if method == "GET" and path in ("/bridge/health", "/health"):
                mode = self.active_transport_mode()
                if mode == "none":
                    mode = "disconnected"
                sess = getattr(self, "session", None)
                prof = getattr(sess, "profile", None) if sess is not None else None
                login_mgr = getattr(self, "login", None)
                health_payload: dict[str, Any] = {
                    "ok": True,
                    "service": "dod_brain",
                    "pid": os.getpid(),
                    "port": self._bridge_port,
                    "db_path": str(self.config.db_path),
                    "connected": self.is_transport_connected(),
                    "transport_mode": mode,
                    "connection_mode": "mudlet",
                    "auth_required": bool(self._bridge_token),
                    "kill_switch": self.kill_switch_active,
                    "operational_state": self.classify_operational_state(),
                    "operating_mode": self.current_operating_mode(),
                    "login_state": login_mgr.state.value if login_mgr is not None else "UNKNOWN",
                    "mud_logged_in": bool(login_mgr.is_logged_in) if login_mgr is not None else False,
                    "active_character": str(prof.name) if (prof is not None and prof.name) else None,
                    "orchestrator_running": bool(getattr(self, "orchestrator", None) is not None and self.orchestrator.running),
                }
                if (not self._bridge_token) or self._is_bridge_token_valid(self._extract_http_token(headers)):
                    health_payload["session_id"] = self._http_session_id
                await self._write_http_json(writer, 200, health_payload)
                return

            if method == "GET" and path == "/bridge/status":
                presented_tok = self._extract_http_token(headers)
                if not (
                    self._is_bridge_token_valid(presented_tok)
                    or self._is_http_session_token_valid(headers)
                ):
                    await self._write_http_json(writer, 401, {"ok": False, "error": "unauthorized"})
                    return
                await self._write_http_json(
                    writer,
                    200,
                    {"ok": True, **self.get_operational_status_payload()},
                )
                return

            if method == "GET" and path == "/bridge/poll":
                req_sid = query.get("session", [None])[0]
                hdr_token = self._extract_http_token(headers)
                has_valid_auth = (
                    (not self._bridge_token)
                    or self._is_bridge_token_valid(hdr_token)
                    or self._is_http_session_token_valid(headers)
                )
                if not has_valid_auth:
                    await self._write_http_json(
                        writer,
                        401,
                        {"ok": False, "error": "unauthorized", "outbound": [], "connected": False},
                    )
                    return

                if self.writer is not None and not self.writer.is_closing():
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, "outbound": [], "connected": False, "stale_session": True},
                    )
                    return

                if (
                    req_sid is None
                    or self._http_session_id is None
                    or not self._http_session_active
                    or req_sid != self._http_session_id
                ):
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, "outbound": [], "connected": False, "stale_session": True},
                    )
                    return

                wait_raw = query.get("wait", ["1.0"])[0]
                try:
                    wait_sec = min(2.0, max(0.0, float(wait_raw)))
                except ValueError:
                    wait_sec = 1.0
                self._http_last_seen = self._clock()
                self._http_heartbeat_seen = True
                if not self._http_outbound_queue and wait_sec > 0 and self._is_http_bridge_active():
                    try:
                        await asyncio.wait_for(self._http_outbound_event.wait(), timeout=wait_sec)
                    except asyncio.TimeoutError:
                        pass
                if (
                    self._http_session_id is None
                    or not self._http_session_active
                    or req_sid != self._http_session_id
                ):
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, "outbound": [], "connected": False, "stale_session": True},
                    )
                    return
                outbound = self._drain_http_outbound()
                await self._write_http_json(
                    writer,
                    200,
                    {
                        "ok": True,
                        "outbound": outbound,
                        "connected": self._is_http_bridge_active(),
                    },
                )
                return

            body_obj: Any = {}
            if raw_body:
                try:
                    body_obj = json.loads(raw_body.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    await self._write_http_json(writer, 400, {"ok": False, "error": "invalid_json"})
                    return

            if method == "POST" and path == "/bridge/connect":
                if not isinstance(body_obj, dict):
                    body_obj = {}
                presented_tok = self._extract_http_token(headers, body_obj)
                if not self._is_bridge_token_valid(presented_tok):
                    logger.warning("Rejected unauthorized Mudlet HTTP /bridge/connect attempt.")
                    await self._write_http_json(writer, 401, {"ok": False, "error": "unauthorized"})
                    return
                await self._close_superseded_luasocket_writer()
                if self._bridge_token:
                    sid = f"mudlet-{secrets.token_urlsafe(18)}"
                else:
                    sid = str(body_obj.get("session_id") or f"http-{int(self._clock())}")
                session_token = secrets.token_urlsafe(24)
                self._http_session_id = sid
                self._http_session_token = session_token
                self._http_session_active = True
                self._http_heartbeat_seen = True
                self._http_last_seen = self._clock()
                self._http_outbound_queue.clear()
                self._http_outbound_event.clear()
                logger.info("Mudlet connected via HTTP bridge (session=%s)", sid)
                hello_pkt = dict(body_obj)
                hello_pkt.pop("token", None)
                if "type" not in hello_pkt:
                    hello_pkt["type"] = "hello"
                await self._handle_bridge_message(hello_pkt)
                await asyncio.sleep(0)
                outbound = self._drain_http_outbound()
                await self._write_http_json(
                    writer,
                    200,
                    {
                        "ok": True,
                        "transport": "http",
                        "session_id": sid,
                        "session_token": session_token,
                        "outbound": outbound,
                    },
                )
                return

            if method == "POST" and path == "/bridge/push":
                if not isinstance(body_obj, dict):
                    await self._write_http_json(writer, 400, {"ok": False, "error": "invalid_payload"})
                    return
                presented_tok = self._extract_http_token(headers, body_obj)
                if not (
                    self._is_bridge_token_valid(presented_tok)
                    or self._is_http_session_token_valid(headers, body_obj)
                ):
                    await self._write_http_json(writer, 401, {"ok": False, "error": "unauthorized"})
                    return
                sid = body_obj.get("session_id")
                if (
                    (self.writer is not None and not self.writer.is_closing())
                    or not self._http_session_active
                    or not self._http_session_id
                    or not sid
                    or str(sid) != self._http_session_id
                ):
                    await self._write_http_json(
                        writer,
                        409,
                        {"ok": False, "stale_session": True, "error": "stale_or_inactive_session"},
                    )
                    return

                packets: list[dict[str, Any]] = []
                if isinstance(body_obj.get("packets"), list):
                    packets = [p for p in body_obj["packets"] if isinstance(p, dict)]
                else:
                    packets = [body_obj]

                self._http_last_seen = self._clock()
                self._http_heartbeat_seen = True
                for pkt in packets:
                    await self._handle_bridge_message(pkt)
                await asyncio.sleep(0)
                outbound = self._drain_http_outbound()
                await self._write_http_json(
                    writer,
                    200,
                    {"ok": True, "outbound": outbound},
                )
                return

            if method == "POST" and path == "/bridge/disconnect":
                if not isinstance(body_obj, dict):
                    body_obj = {}
                presented_tok = self._extract_http_token(headers, body_obj)
                if not (
                    self._is_bridge_token_valid(presented_tok)
                    or self._is_http_session_token_valid(headers, body_obj)
                ):
                    await self._write_http_json(writer, 401, {"ok": False, "error": "unauthorized"})
                    return
                sid = body_obj.get("session_id")
                if (
                    not self._http_session_active
                    or not self._http_session_id
                    or (sid is not None and str(sid) != self._http_session_id)
                ):
                    await self._write_http_json(writer, 200, {"ok": True, "stale_session": True})
                    return
                self._http_session_active = False
                self._http_session_id = None
                self._http_session_token = None
                self._http_heartbeat_seen = False
                self._http_last_seen = 0.0
                self._http_outbound_queue.clear()
                self._http_outbound_event.set()
                self.engage_botstop("http_bridge_disconnected")
                await self._write_http_json(writer, 200, {"ok": True})
                return

            if path.startswith("/bridge/verify/"):
                presented_tok = self._extract_http_token(headers, body_obj if isinstance(body_obj, dict) else None)
                if not (
                    self._is_bridge_token_valid(presented_tok)
                    or self._is_http_session_token_valid(headers, body_obj if isinstance(body_obj, dict) else None)
                ):
                    await self._write_http_json(writer, 401, {"ok": False, "error": "unauthorized"})
                    return

                if method == "GET" and path == "/bridge/verify/status":
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, **self.verifier.get_status()},
                    )
                    return

                if method == "POST" and path == "/bridge/verify/start":
                    opts = body_obj if isinstance(body_obj, dict) else {}
                    start_res = self.verifier.start_run(
                        resume=bool(opts.get("resume", True)),
                        force=bool(opts.get("force", False)),
                        allow_state_changing=bool(opts.get("allow_state_changing", True)),
                        allow_combat=bool(opts.get("allow_combat", True)),
                        max_duration_sec=min(900.0, max(10.0, float(opts.get("max_duration_sec", 300.0)))),
                    )
                    await self._write_http_json(
                        writer,
                        200 if not start_res.get("blocked") else 409,
                        {"ok": not bool(start_res.get("blocked")), **start_res},
                    )
                    return

                if method == "POST" and path == "/bridge/verify/stop":
                    self.verifier.request_stop("http_verify_stop")
                    self.engage_botstop("verify_stop")
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, "status": self.verifier.get_status()},
                    )
                    return

                if method == "GET" and path == "/bridge/verify/report":
                    rep = self.verifier.generate_and_save_report()
                    await self._write_http_json(
                        writer,
                        200,
                        {
                            "ok": True,
                            "report_path": rep["report_path"],
                            "latest_report_path": rep["latest_report_path"],
                            "summary": rep["summary"],
                            "report_text": rep["report_text"],
                        },
                    )
                    return

            if method == "POST" and path == "/bridge/control":
                if not isinstance(body_obj, dict):
                    await self._write_http_json(writer, 400, {"ok": False, "error": "invalid_payload"})
                    return
                presented_tok = self._extract_http_token(headers, body_obj)
                if not (
                    self._is_bridge_token_valid(presented_tok)
                    or self._is_http_session_token_valid(headers, body_obj)
                ):
                    await self._write_http_json(writer, 401, {"ok": False, "error": "unauthorized"})
                    return

                action = str(body_obj.get("action") or "").strip().lower()
                reason = str(body_obj.get("reason") or f"http_control:{action or 'unknown'}").strip()

                if action == "botstop":
                    self._mudlet_enabled_flag = False
                    self._user_botstop_tripped = True
                    self.engage_botstop(reason)
                    await self.orchestrator.push_status_now()
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, "action": "botstop", "status": self.get_operational_status_payload()},
                    )
                    return

                if action == "botstart":
                    if self._simulation_isolated:
                        await self._write_http_json(
                            writer,
                            409,
                            {"ok": False, "error": "simulation_isolated", "message": "Cannot start live play in simulation_isolated mode."},
                        )
                        return
                    if not self.is_transport_connected():
                        await self._write_http_json(
                            writer,
                            409,
                            {
                                "ok": False,
                                "error": "bridge_disconnected",
                                "message": "Mudlet bridge is not connected. Run #botconnect in Mudlet first.",
                            },
                        )
                        return
                    if self.active_transport_mode() == "dev_telnet_research" or self.runtime_phase == "dev_research":
                        await self._write_http_json(
                            writer,
                            409,
                            {
                                "ok": False,
                                "error": "dev_research_active",
                                "message": "Cannot start Mudlet gameplay while dev_research Telnet phase is active.",
                            },
                        )
                        return
                    if getattr(self, "verifier", None) is not None and self.verifier.is_running():
                        self.verifier.request_stop("switched_to_botstart")
                    self._user_botstop_tripped = False
                    self._mudlet_enabled_flag = True
                    self.kill_switch_active = False
                    self.db.set_kv("kill_switch_active", False)
                    self.start_autonomous_if_ready()
                    await self.orchestrator.push_status_now()
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, "action": "botstart", "status": self.get_operational_status_payload()},
                    )
                    return

                if action == "botstatus":
                    await self.orchestrator.push_status_now()
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, "action": "botstatus", "status": self.get_operational_status_payload()},
                    )
                    return

                if action == "restore_prompt":
                    if not self.is_transport_connected():
                        await self._write_http_json(
                            writer,
                            409,
                            {"ok": False, "error": "bridge_disconnected", "message": "Connect Mudlet before restoring prompt."},
                        )
                        return
                    await self.prompt_manager.restore_prompts()
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, "action": "restore_prompt", "status": self.get_operational_status_payload()},
                    )
                    return

                if action == "disconnect_mudlet":
                    if self.writer is not None and not self.writer.is_closing():
                        try:
                            await self._write_json({"type": "control", "action": "halt"})
                        except Exception:
                            pass
                        await self._close_superseded_luasocket_writer()
                    self._http_session_active = False
                    self._http_session_id = None
                    self._http_session_token = None
                    self._http_heartbeat_seen = False
                    self._http_last_seen = 0.0
                    self._http_outbound_queue.clear()
                    self._http_outbound_event.set()
                    self._mudlet_enabled_flag = False
                    self._user_botstop_tripped = True
                    self.engage_botstop(reason or "operator_disconnect_mudlet")
                    await self._write_http_json(
                        writer,
                        200,
                        {
                            "ok": True,
                            "action": "disconnect_mudlet",
                            "status": self.get_operational_status_payload(),
                        },
                    )
                    return

                if action == "set_mode":
                    req_mode = str(body_obj.get("mode") or "").strip().lower()
                    if req_mode == "mudlet_gameplay":
                        rec = await self.activate_mudlet_gameplay_mode(reason="http_control_set_mode")
                        await self._write_http_json(
                            writer,
                            200,
                            {
                                "ok": True,
                                "action": "set_mode",
                                "mode": req_mode,
                                "transition": rec,
                                "status": self.get_operational_status_payload(),
                            },
                        )
                        return
                    if req_mode == "autonomous_verification":
                        self._mudlet_enabled_flag = False
                        self.engage_botstop("mode_switch:autonomous_verification")
                        await self._write_http_json(
                            writer,
                            200,
                            {
                                "ok": True,
                                "action": "set_mode",
                                "mode": req_mode,
                                "note": "Gameplay halted; call /bridge/verify/start or #botverify to begin verification.",
                                "status": self.get_operational_status_payload(),
                            },
                        )
                        return
                    if req_mode == "dev_research":
                        confirm_tok = str(body_obj.get("confirm") or "")
                        try:
                            rec = self.reset_for_dev_research(confirm=confirm_tok, reason="http_control_set_mode")
                        except (ValueError, RuntimeError) as exc:
                            await self._write_http_json(
                                writer,
                                409,
                                {"ok": False, "error": "mode_transition_blocked", "message": str(exc)},
                            )
                            return
                        await self._write_http_json(
                            writer,
                            200,
                            {
                                "ok": True,
                                "action": "set_mode",
                                "mode": req_mode,
                                "transition": rec,
                                "status": self.get_operational_status_payload(),
                            },
                        )
                        return
                    await self._write_http_json(
                        writer,
                        400,
                        {"ok": False, "error": "invalid_mode", "message": f"Unsupported mode {req_mode!r}."},
                    )
                    return

                if action == "shutdown":
                    self._mudlet_enabled_flag = False
                    self.engage_botstop("http_shutdown")
                    if self._shutdown_event is not None:
                        self._shutdown_event.set()
                    await self._write_http_json(
                        writer,
                        200,
                        {"ok": True, "action": "shutdown", "shutting_down": True},
                    )
                    return

                await self._write_http_json(
                    writer,
                    400,
                    {"ok": False, "error": "invalid_action", "message": f"Unknown control action {action!r}."},
                )
                return

            await self._write_http_json(writer, 404, {"ok": False, "error": "not_found"})
        except Exception as exc:
            logger.debug("HTTP bridge error: %s", exc)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if self._simulation_isolated:
            writer.close()
            raise RuntimeError("Live bridge client connections are disabled in simulation_isolated mode")
        addr = writer.get_extra_info("peername")
        try:
            first_bytes = await reader.readline()
        except Exception:
            writer.close()
            return
        if not first_bytes:
            writer.close()
            return

        if first_bytes.lstrip().startswith((b"GET ", b"POST ", b"HEAD ", b"OPTIONS ")):
            await self._handle_http_client(first_bytes, reader, writer)
            return

        first_line = first_bytes.decode("utf-8", errors="replace").strip()
        try:
            first_msg = json.loads(first_line)
        except json.JSONDecodeError:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return

        if not isinstance(first_msg, dict):
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return

        if not self._is_bridge_token_valid(first_msg.get("token")):
            logger.warning("Rejected unauthorized Mudlet LuaSocket connection.")
            try:
                writer.write((json.dumps({"type": "error", "error": "unauthorized"}) + "\n").encode("utf-8"))
                await writer.drain()
            except Exception:
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return

        if first_msg.get("type") != "hello":
            try:
                writer.write((json.dumps({"type": "error", "error": "hello_required"}) + "\n").encode("utf-8"))
                await writer.drain()
            except Exception:
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return

        await self._close_superseded_luasocket_writer()
        safe_addr = scrub_log_text(str(addr)) if addr is not None else "unknown"
        logger.info("Mudlet connected from %s (LuaSocket TCP)", safe_addr)
        self.writer = writer
        self._luasocket_last_seen = self._clock()
        self._http_session_active = False
        self._http_session_id = None
        self._http_session_token = None
        self._http_heartbeat_seen = False
        self._http_last_seen = 0.0
        self._http_outbound_event.set()

        try:
            first_clean = dict(first_msg)
            first_clean.pop("token", None)
            await self._handle_bridge_message(first_clean)
            while True:
                raw_bytes = await reader.readline()
                if not raw_bytes:
                    break
                line = raw_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    self._luasocket_last_seen = self._clock()
                    await self._handle_bridge_message(msg)
        except (ConnectionError, EOFError, asyncio.IncompleteReadError):
            pass
        finally:
            if self.writer is writer:
                self.engage_botstop("socket_disconnected")
                self.writer = None
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def shutdown(self) -> None:
        self.engage_botstop("shutdown")
        await self._close_superseded_luasocket_writer()
        self._http_session_active = False
        self._http_session_id = None
        self._http_session_token = None
        if self.orchestrator._status_task is not None and not self.orchestrator._status_task.done():
            self.orchestrator._status_task.cancel()
            try:
                await self.orchestrator._status_task
            except asyncio.CancelledError:
                pass
        if self._login_worker_task is not None and not self._login_worker_task.done():
            self._login_worker_task.cancel()
            try:
                await self._login_worker_task
            except asyncio.CancelledError:
                pass

    async def run(self) -> None:
        if self._simulation_isolated:
            raise RuntimeError("Refusing live bridge server bind in simulation_isolated mode.")
        is_loopback = str(self._bridge_host).strip().lower() in ("127.0.0.1", "::1", "localhost")
        if not is_loopback and not self._bridge_token:
            raise RuntimeError(
                "Refusing to bind BotBrain to non-loopback host without DOD_BRIDGE_TOKEN."
            )
        self._shutdown_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    loop.add_signal_handler(sig, self._shutdown_event.set)
                except (NotImplementedError, RuntimeError):
                    pass

        self.startup_knowledge_summary = self.inspect_persistent_knowledge()
        enforce_readiness = bool(
            self._require_populated_knowledge
            or self._require_existing_db
            or self._verify_db_integrity
        )
        if enforce_readiness and not self.startup_knowledge_summary.get("ready"):
            missing_preview = ", ".join(list(self.startup_knowledge_summary.get("missing") or [])[:6])
            self.halt_with_alert(
                f"Persistent knowledge incomplete ({missing_preview}) — rebuild dod_master.db first.",
                reason="persistent_knowledge_incomplete",
            )
        server = await asyncio.start_server(
            self.handle_client, self._bridge_host, self._bridge_port
        )
        addrs = ", ".join(str(s.getsockname()) for s in server.sockets)
        logger.info(
            "DoD Python Brain listening on %s (DB: %s, mode: mudlet, knowledge=%s)",
            addrs,
            self.config.db_path,
            self.startup_knowledge_summary.get("status"),
        )
        async with server:
            serve_task = asyncio.create_task(server.serve_forever())
            stop_task = asyncio.create_task(self._shutdown_event.wait())
            done, pending = await asyncio.wait(
                {serve_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            for t in done:
                if t is serve_task and not t.cancelled():
                    exc = t.exception()
                    if exc is not None:
                        raise exc


async def _run_cli(args: argparse.Namespace) -> None:
    base_cfg = BotConfig(
        env_file=args.env_file or None,
        profiles_path=args.profiles or BotConfig.profiles_path,
        credentials_path=args.credentials or BotConfig.credentials_path,
    )
    resolved_db = resolve_db_path(base_cfg, explicit_db_path=args.db)
    bridge_cfg = resolve_bridge_config(base_cfg)
    listen_host = str(args.host or bridge_cfg["host"] or "127.0.0.1")
    listen_port = int(args.port or bridge_cfg["port"] or 4765)
    cfg = BotConfig(
        host=listen_host,
        port=listen_port,
        env_file=base_cfg.env_file,
        db_path=str(resolved_db),
        profiles_path=base_cfg.profiles_path,
        credentials_path=base_cfg.credentials_path,
        connection_mode="mudlet",
    )
    configure_live_logging(cfg.live_log_path)
    req_populated = bool(getattr(args, "require_populated_db", False))
    brain = BotBrain(
        cfg,
        require_existing_db=bool(getattr(args, "require_existing_db", False) or req_populated),
        verify_db_integrity=True,
        require_populated_knowledge=req_populated,
    )
    brain._bridge_host = listen_host
    brain._bridge_port = listen_port
    try:
        if req_populated:
            brain.verify_local_runtime_db(fail_if_unpopulated=True)
        await brain.run()
    finally:
        await brain.shutdown()
        brain.db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Dawn of Demise Bot Brain (Mudlet Bridge)")
    parser.add_argument("--host", default=None, help="Bridge listen host (default DOD_BRIDGE_HOST or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bridge listen port (default DOD_BRIDGE_PORT or 4765)")
    parser.add_argument("--db", default=None, help="SQLite DB path (default DOD_DB_PATH or dod_master.db)")
    parser.add_argument("--profiles", default=None, help="Profiles JSON path (default dod_profiles.json)")
    parser.add_argument("--credentials", default=None, help="Local credentials JSON path (default dod_local_credentials.json)")
    parser.add_argument("--env-file", default=None, help="Optional .env file path")
    parser.add_argument(
        "--require-existing-db",
        action="store_true",
        help="Fail immediately if the target SQLite DB does not already exist instead of creating a new DB",
    )
    parser.add_argument(
        "--require-populated-db",
        action="store_true",
        help="Fail closed if the target SQLite DB is missing, corrupt, schema-incompatible, or unpopulated",
    )
    _cli_args = parser.parse_args()
    asyncio.run(_run_cli(_cli_args))
