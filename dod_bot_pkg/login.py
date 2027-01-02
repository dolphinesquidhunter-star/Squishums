"""Existing-Character Login, Quit & Reconnect State Machine for Dawn of Demise (Python 3.10+ stdlib only).

Exact verified DoD login sequence:
1. "Enter your character's name or type NEW:" -> send character name (lowercase accepted)
2. "Password:" -> send password (from local gitignored credentials only, NEVER logged)
3. Informational lines follow ("Last connected from: <ip>", welcome text, laws,
   wiki/forum links, "Recent Changes:", quote) -> DO NOT respond; NEVER store/log the IP
4. "Press [ENTER]" -> send empty line ("") via CommandGate(allow_empty=True)
5. "Fading from reality into the Dawn of Demise..." -> room desc -> first game prompt
   marks login complete!

Logout (`quit`):
- No confirmation required; server prints a quote and closes connection.
- A closed connection after bot sent `quit` is NORMAL, NOT an error, and MUST NOT auto-reconnect.

Unexpected disconnect:
- Lua triggers Mudlet reconnect() with increasing backoff (max 5 attempts) and notifies Python.
- Python runs ensure_logged_in().
- Any unknown login screen (e.g. "already playing") is logged to `unknown_lines`,
  halts the bot, and reports clearly — NEVER guesses!
"""

from __future__ import annotations

import asyncio
import logging
import re
from enum import Enum
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import ActiveCharacterSession, is_placeholder_profile
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.parser import StreamParser, strip_ansi

logger = logging.getLogger("dod_login")

LAST_CONNECTED_IP_RE = re.compile(
    r"(Last connected from:\s*)(.+)$", re.IGNORECASE
)
NAME_PROMPT_RE = re.compile(
    r"Enter your character'?s name or type NEW\s*:?", re.IGNORECASE
)
PASSWORD_PROMPT_RE = re.compile(r"^Password\s*:?\s*$", re.IGNORECASE)
PRESS_ENTER_RE = re.compile(r"Press\s*\[?ENTER\]?", re.IGNORECASE)
FADING_WORLD_RE = re.compile(
    r"Fading from reality into the Dawn of Demise", re.IGNORECASE
)

# Known informational MOTD lines to ignore silently (never respond, never log as unknown)
INFO_LINE_HINTS = (
    "last connected from:",
    "welcome to dawn of demise",
    "laws",
    "wiki",
    "forum",
    "http://",
    "https://",
    "recent changes:",
    "motd",
)

# Dangerous/unknown login screens where guessing is forbidden
UNKNOWN_LOGIN_SCREEN_RE = re.compile(
    r"(already playing|wrong password|invalid password|bad password|incorrect password|"
    r"no such player exists|please check your spelling, or type new|"
    r"create a new character|select your sex|choose your race|choose your class|"
    r"reconnect\?|do you wish to reconnect|enter new password|confirm password)",
    re.IGNORECASE,
)


MAX_RECONNECT_ATTEMPTS = 5

IDLE_KICK_RE = re.compile(
    r"(disappear into the void|idle too long|idle disconnect|kicked for inactivity|timed out due to inactivity)",
    re.IGNORECASE,
)

HALLUCINATION_IDLE_RE = re.compile(
    r"(hallucinat|pink elephant|tiny (?:fairies|elves|demons)|dancing before your eyes|imagine things|mind drifts|void whispers)",
    re.IGNORECASE,
)

HILOREX_NEW_CHAR_RE = re.compile(
    r"(?:do you know how to play|say yes or no|first time playing(?:\s+on\s+the\s+dawn)?|first time in dawn of demise|new player.*help|would you like.*(?:help|tutorial|instructions))",
    re.IGNORECASE,
)


def get_reconnect_backoff_sec(attempt: int) -> float:
    """Strictly increasing exponential backoff (2, 4, 8, 16, 32s for attempts 1..5)."""
    return float(2 ** max(1, int(attempt)))


ALREADY_PLAYING_RE = re.compile(r"^Already playing\.\.\. Kicking off old connection\.$", re.IGNORECASE)


class LoginState(str, Enum):
    LOGGED_IN = "LOGGED_IN"
    DISCONNECTED = "DISCONNECTED"
    WAIT_NAME = "WAIT_NAME"
    WAIT_PASSWORD = "WAIT_PASSWORD"
    MOTD_INFO = "MOTD_INFO"
    WAIT_ENTER = "WAIT_ENTER"
    ENTERING_WORLD = "ENTERING_WORLD"
    QUITTING = "QUITTING"
    LOGGED_OUT_CLEAN = "LOGGED_OUT_CLEAN"
    RECONNECTING = "RECONNECTING"
    ERROR_UNKNOWN_SCREEN = "ERROR_UNKNOWN_SCREEN"
    ERROR_RECONNECT_EXHAUSTED = "ERROR_RECONNECT_EXHAUSTED"


def scrub_sensitive_incoming_line(line: str) -> tuple[bool, str]:
    """Scrub IP addresses from 'Last connected from: <ip>' so IPs are never stored or logged."""
    if LAST_CONNECTED_IP_RE.search(line):
        scrubbed = LAST_CONNECTED_IP_RE.sub(r"\1[REDACTED]", line)
        return True, scrubbed
    return False, line


class LoginManager:
    """Manages existing-character login, clean quit, and reconnect recovery."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        session_provider: Callable[[], Optional[ActiveCharacterSession]],
        *,
        on_halt_and_report: Optional[Callable[[str], None]] = None,
        initially_logged_in: bool = True,
    ) -> None:
        self.db = db
        self.gate = gate
        self._session_provider = session_provider
        self._on_halt_and_report = on_halt_and_report
        self.parser = StreamParser()

        # Version 1 attaches to an already-logged-in character by default
        self.state: LoginState = (
            LoginState.LOGGED_IN if initially_logged_in else LoginState.DISCONNECTED
        )
        self.quit_requested: bool = False
        self.reconnect_attempts: int = 0
        self.last_error: Optional[str] = None
        self.hilorex_prompt_seen: bool = False
        self.hilorex_answered: bool = False
        self._world_prompt_seen: bool = False
        self._capturing_hilorex_guide: bool = False
        self._hilorex_reply_lines: list[str] = []
        self._pending_hilorex_lines: list[str] = []
        self._logged_in_event = asyncio.Event()
        if initially_logged_in:
            self._logged_in_event.set()

    @property
    def is_logged_in(self) -> bool:
        return self.state == LoginState.LOGGED_IN

    def has_valid_live_credentials(self) -> tuple[bool, str]:
        """Verify an active, non-placeholder profile and non-empty password exist."""
        sess = self._session_provider()
        if not sess or not str(sess.profile.name or "").strip():
            return False, "missing_session_profile"
        if is_placeholder_profile(sess.profile):
            return False, "placeholder_profile"
        if not sess.credentials or not sess.credentials.get_password_for_login():
            return False, "missing_credentials"
        return True, "ok"

    def prepare_for_login(self) -> None:
        self.quit_requested = False
        self.last_error = None
        if self.state in (
            LoginState.DISCONNECTED,
            LoginState.LOGGED_OUT_CLEAN,
            LoginState.RECONNECTING,
        ):
            self.state = LoginState.WAIT_NAME
            self._world_prompt_seen = False
            self._logged_in_event.clear()

    def prepare_for_character_creation(self) -> None:
        """Reset login & starter-guide state before creating or entering with a new character."""
        self.quit_requested = False
        self.last_error = None
        self.reconnect_attempts = 0
        self.hilorex_prompt_seen = False
        self.hilorex_answered = False
        self._capturing_hilorex_guide = False
        self._hilorex_reply_lines = []
        self._pending_hilorex_lines = []
        self._world_prompt_seen = False
        self.state = LoginState.DISCONNECTED
        self._logged_in_event.clear()

    async def send_quit(self) -> bool:
        """Initiate intentional `quit` (no confirmation required in DoD)."""
        self.quit_requested = True
        self.state = LoginState.QUITTING
        self._logged_in_event.clear()
        try:
            await self.gate.send("quit", cooldown_key="login:quit", respect_cooldown=False)
            return True
        except FailedActionError as exc:
            self.last_error = str(exc)
            return False

    def on_mud_disconnected(self, reason: Optional[str] = None) -> dict[str, Any]:
        """Handle MUD TCP socket close notification from Mudlet."""
        self._logged_in_event.clear()
        if self.quit_requested or self.state == LoginState.QUITTING:
            self.quit_requested = False
            self.reconnect_attempts = 0
            self.state = LoginState.LOGGED_OUT_CLEAN
            self.last_error = None
            logger.info("Clean logout completed after quit; auto-reconnect suppressed.")
            return {
                "normal_quit": True,
                "should_reconnect": False,
                "state": self.state.value,
                "backoff_sec": 0.0,
            }

        self.reconnect_attempts += 1
        if self.reconnect_attempts > MAX_RECONNECT_ATTEMPTS:
            self.state = LoginState.ERROR_RECONNECT_EXHAUSTED
            self.last_error = (
                f"max_reconnect_attempts_exceeded:{self.reconnect_attempts - 1}"
                + (f" ({reason})" if reason else "")
            )
            if self._on_halt_and_report is not None:
                self._on_halt_and_report(self.last_error)
            logger.error("Reconnect watchdog exhausted after %d attempts — pausing.", MAX_RECONNECT_ATTEMPTS)
            return {
                "normal_quit": False,
                "should_reconnect": False,
                "exhausted": True,
                "state": self.state.value,
                "attempt": self.reconnect_attempts - 1,
                "backoff_sec": 0.0,
            }

        self.state = LoginState.RECONNECTING
        backoff_sec = get_reconnect_backoff_sec(self.reconnect_attempts)
        logger.warning(
            "Unexpected MUD disconnect detected (reconnect attempt %d/%d, backoff=%ss).",
            self.reconnect_attempts,
            MAX_RECONNECT_ATTEMPTS,
            backoff_sec,
        )
        return {
            "normal_quit": False,
            "should_reconnect": True,
            "exhausted": False,
            "state": self.state.value,
            "attempt": self.reconnect_attempts,
            "backoff_sec": backoff_sec,
        }

    def on_reconnect_exhausted(self, reason: str = "max_reconnect_attempts_exceeded") -> dict[str, Any]:
        self._logged_in_event.clear()
        self.state = LoginState.ERROR_RECONNECT_EXHAUSTED
        self.last_error = reason
        if self._on_halt_and_report is not None:
            self._on_halt_and_report(reason)
        return {"normal_quit": False, "should_reconnect": False, "exhausted": True, "state": self.state.value}

    @staticmethod
    def classify_idle_or_hallucination(line: str, survival: Any) -> Optional[dict[str, Any]]:
        clean = strip_ansi(line).strip()
        if not clean:
            return None
        if IDLE_KICK_RE.search(clean):
            return {"kind": "idle_kick", "should_reconnect": True, "line": clean}
        if HALLUCINATION_IDLE_RE.search(clean):
            ok_align, align_reason = survival.check_alignment_in_range()
            if ok_align:
                return {"kind": "idle_warning", "keepalive_needed": True, "line": clean}
            return {
                "kind": "alignment_hallucination",
                "keepalive_needed": False,
                "reason": align_reason,
                "line": clean,
            }
        return None

    def on_mud_reconnected(self) -> None:
        self.quit_requested = False
        self.last_error = None
        self.state = LoginState.WAIT_NAME
        self._world_prompt_seen = False
        self._logged_in_event.clear()

    async def process_line(self, raw_line: str) -> dict[str, Any]:
        """Process one incoming MUD line during login/relogin; never stores IPs or passwords."""
        _, scrubbed = scrub_sensitive_incoming_line(strip_ansi(raw_line))
        clean = scrubbed.strip()
        if not clean:
            return {"handled": False, "state": self.state.value}
        if self.state in (LoginState.ERROR_UNKNOWN_SCREEN, LoginState.ERROR_RECONNECT_EXHAUSTED):
            return {"handled": True, "action": "already_halted", "state": self.state.value, "error": self.last_error}

        # Check for first game prompt -> login complete (and flush any captured Hilorex say-no guide)
        if self.parser.try_parse_prompt(clean, scrubbed) is not None:
            self._world_prompt_seen = True
            if self._capturing_hilorex_guide and self._hilorex_reply_lines:
                raw_guide = "\n".join(self._hilorex_reply_lines).strip()
                if raw_guide:
                    self.db.upsert_starter_guide("say_no", raw_guide, {"answered": "say no"})
                    self.db.set_kv("hilorex_say_no_done", True)
                self._capturing_hilorex_guide = False
            if self.state != LoginState.LOGGED_IN:
                self.state = LoginState.LOGGED_IN
                self.reconnect_attempts = 0
                self.last_error = None
                logger.info("Game prompt observed — existing-character login complete.")
                if self.hilorex_prompt_seen and not self.hilorex_answered:
                    await self.answer_hilorex_say_no(prompt_lines=list(self._pending_hilorex_lines))
                self._logged_in_event.set()
                return {"handled": True, "action": "login_complete", "state": self.state.value}
            return {"handled": False, "state": self.state.value}

        if HILOREX_NEW_CHAR_RE.search(clean):
            self.hilorex_prompt_seen = True
            if clean not in self._pending_hilorex_lines and len(self._pending_hilorex_lines) < 20:
                self._pending_hilorex_lines.append(clean)
            self.db.set_kv("hilorex_new_char_prompt_seen", True)
            if self.state == LoginState.LOGGED_IN and not self.hilorex_answered:
                return await self.answer_hilorex_say_no(prompt_lines=list(self._pending_hilorex_lines))
            return {"handled": True, "action": "hilorex_prompt_queued", "state": self.state.value}

        if self._capturing_hilorex_guide:
            if len(self._hilorex_reply_lines) < 200:
                self._hilorex_reply_lines.append(clean)
            self.db.upsert_starter_guide(
                "say_no", "\n".join(self._hilorex_reply_lines), {"answered": "say no"}
            )
            self.db.set_kv("hilorex_say_no_done", True)

        # Normal server notice when the character is still connected elsewhere
        # (for example after a dropped link): the game takes over and enters the world.
        if not self._world_prompt_seen and ALREADY_PLAYING_RE.match(clean.strip()):
            self.state = LoginState.ENTERING_WORLD
            self._logged_in_event.clear()
            return {"handled": True, "action": "session_takeover", "state": self.state.value}

        if self.state == LoginState.LOGGED_IN:
            # Handle attaching to a live login screen when initialized with initially_logged_in=True
            is_live_login_prompt = bool(
                NAME_PROMPT_RE.search(clean)
                or PASSWORD_PROMPT_RE.match(clean)
                or PRESS_ENTER_RE.search(clean)
                or FADING_WORLD_RE.search(clean)
            )
            if is_live_login_prompt:
                self._logged_in_event.clear()
                self._world_prompt_seen = False
                self.reconnect_attempts = 0
                self.last_error = None
                self.state = LoginState.WAIT_NAME
            elif (not self._world_prompt_seen) and UNKNOWN_LOGIN_SCREEN_RE.search(clean):
                return self._abort_unknown_screen(clean)
            else:
                return {"handled": False, "state": self.state.value}

        if self.state == LoginState.QUITTING:
            # Quote lines printed before server closes socket after quit are normal
            return {"handled": True, "action": "quit_banner_ignored", "state": self.state.value}

        # Unknown / unexpected screen check (NEVER guess!)
        if UNKNOWN_LOGIN_SCREEN_RE.search(clean):
            return self._abort_unknown_screen(clean)

        # Step 1: Character name prompt
        if NAME_PROMPT_RE.search(clean):
            sess = self._session_provider()
            if not sess or not sess.profile.name:
                return self._abort_unknown_screen(f"Missing character name for prompt: {clean}")
            if is_placeholder_profile(sess.profile):
                return self._abort_unknown_screen(
                    "Placeholder ExampleChar profile cannot be used for live login"
                )
            self.state = LoginState.WAIT_PASSWORD
            await self.gate.send(
                sess.profile.name.lower(),
                cooldown_key="login:char_name",
                respect_cooldown=False,
            )
            return {"handled": True, "action": "sent_name", "state": self.state.value}

        # Step 2: Password prompt
        if PASSWORD_PROMPT_RE.match(clean):
            sess = self._session_provider()
            if not sess or not sess.credentials:
                return self._abort_unknown_screen("Missing local credentials for Password prompt")
            self.state = LoginState.MOTD_INFO
            pw = sess.credentials.get_password_for_login()
            await self.gate.send(
                pw,
                cooldown_key="login:password",
                respect_cooldown=False,
                log_as="***PASSWORD***",
            )
            return {"handled": True, "action": "sent_password", "state": self.state.value}

        # Step 4: Press [ENTER]
        if PRESS_ENTER_RE.search(clean):
            self.state = LoginState.ENTERING_WORLD
            await self.gate.send(
                "",
                cooldown_key="login:press_enter",
                respect_cooldown=False,
                allow_empty=True,
                log_as="<ENTER>",
            )
            return {"handled": True, "action": "sent_enter", "state": self.state.value}

        # Step 5: Fading from reality...
        if FADING_WORLD_RE.search(clean):
            self.state = LoginState.ENTERING_WORLD
            return {"handled": True, "action": "entering_world", "state": self.state.value}

        # Step 3: Ignore pre-prompt banners/ASCII art and trailing stream lines during login/reconnect
        if self.state in (
            LoginState.RECONNECTING,
            LoginState.WAIT_NAME,
            LoginState.WAIT_PASSWORD,
            LoginState.MOTD_INFO,
            LoginState.ENTERING_WORLD,
        ):
            # Pre-prompt banners or informational text during MOTD / room entry: do NOT reply or abort!
            return {"handled": True, "action": "ignored_info", "state": self.state.value}

        # Unrecognized prompt while in WAIT_ENTER / DISCONNECTED / ERROR_* -> halt & report
        return self._abort_unknown_screen(clean)

    def _abort_unknown_screen(self, clean_line: str) -> dict[str, Any]:
        self.state = LoginState.ERROR_UNKNOWN_SCREEN
        self.last_error = f"unknown_login_screen:{clean_line}"
        self._logged_in_event.clear()
        self.db.log_unknown_line(
            raw_ansi=clean_line,
            plain_text=clean_line,
            context_mode="login",
            room_vnum=None,
            in_combat=False,
        )
        if self._on_halt_and_report is not None:
            self._on_halt_and_report(self.last_error)
        logger.error("Unknown login screen encountered (%s) — halting instead of guessing.", clean_line)
        return {
            "handled": True,
            "action": "aborted_unknown_screen",
            "state": self.state.value,
            "error": self.last_error,
        }

    async def answer_hilorex_say_no(
        self, prompt_lines: Optional[list[str]] = None
    ) -> dict[str, Any]:
        """Answer 'say no' to Hilorex's new-character prompt and persist returned guide text."""
        self.hilorex_prompt_seen = True
        self.hilorex_answered = True
        self._capturing_hilorex_guide = True
        self._hilorex_reply_lines = [
            strip_ansi(l).strip() for l in (prompt_lines or self._pending_hilorex_lines or []) if strip_ansi(l).strip()
        ]
        try:
            res = await self.gate.send(
                "say no",
                cooldown_key="login:hilorex_say_no",
                respect_cooldown=False,
            )
            plain_lines = [
                strip_ansi(l).strip() for l in (res.lines or []) if strip_ansi(l).strip()
            ]
        except FailedActionError as exc:
            self.hilorex_answered = False
            plain_lines = [f"failed:{exc}"]
        combined = self._hilorex_reply_lines + plain_lines
        raw_text = "\n".join(combined).strip()
        if raw_text:
            self.db.upsert_starter_guide("say_no", raw_text, {"answered": "say no"})
        self.db.set_kv("hilorex_say_no_done", True)
        self._capturing_hilorex_guide = False
        return {
            "handled": True,
            "action": "hilorex_say_no",
            "lines": plain_lines,
            "raw_text": raw_text,
            "state": self.state.value,
        }

    async def ensure_logged_in(self, timeout_sec: float = 30.0) -> bool:
        """Wait for existing-character login flow to reach LOGGED_IN or halt on error."""
        if self.is_logged_in:
            return True
        if self.state == LoginState.LOGGED_OUT_CLEAN:
            return False
        if self.state == LoginState.ERROR_UNKNOWN_SCREEN:
            return False
        try:
            await asyncio.wait_for(self._logged_in_event.wait(), timeout=timeout_sec)
            return self.is_logged_in
        except asyncio.TimeoutError:
            if self.state != LoginState.LOGGED_IN:
                self.last_error = f"login_timeout_in_state:{self.state.value}"
            return False
