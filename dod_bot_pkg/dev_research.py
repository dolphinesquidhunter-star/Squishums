"""DEVELOPMENT-ONLY live direct Telnet research session for Dawn of Demise.

Two-phase transport contract:
- PHASE 1 (`dev_research`): Direct Telnet (`TelnetLineClient`) is used ONLY during
  development for authenticated HLIST archival, world inspection, and controlled live
  experiments. Every command is routed through `CommandGate` and `#botstop` remains
  enforced. Autonomous gameplay (`BotOrchestrator` loop) is forbidden while connected
  via direct Telnet, and Mudlet cannot be attached simultaneously.
- PHASE 2 (`mudlet_gameplay`): Activating Mudlet-only autonomous gameplay immediately
  closes any direct Telnet socket, persists `mudlet_gameplay_locked = True` in
  `BotDatabase`, prevents direct Telnet from sending commands or reconnecting, and
  preserves every archived help file, map, room, relationship, and experiment record
  acquired during Phase 1 for Mudlet-exclusive gameplay.

Security & evidentiary integrity:
- Credentials come strictly from existing `load_active_character_session()` / local
  gitignored `dod_local_credentials.json` or `.env`/env vars. Never hardcoded, logged,
  or persisted to SQLite.
- Synthetic/simulated responses are rejected as live research evidence.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import socket
import time
import uuid
from typing import Any, Callable, Mapping, Optional

from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.config import (
    BotConfig,
    is_placeholder_profile,
    load_active_character_session,
    load_research_character_session,
    resolve_db_path,
    resolve_mud_connection_config,
    scrub_log_text,
    validate_startup_credentials,
)
from dod_bot_pkg.db import VALID_RESEARCH_EVIDENCE_PROVENANCES, inspect_sqlite_readonly
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.parser import strip_ansi
from dod_bot_pkg.telnet_client import TelnetLineClient

logger = logging.getLogger("dod_dev_research")

DEFAULT_SAFE_INSPECT_COMMANDS: tuple[str, ...] = (
    "look",
    "where",
    "score",
    "quests",
    "exits",
    "affected",
    "commands",
    "areas",
    "inventory",
    "equipment",
    "worth",
    "time",
    "weather",
    "slist",
    "statreport",
    "who",
    "balance",
    "group",
    "deities",
)


class ResearchTransportDisabledError(RuntimeError):
    """Raised when direct Telnet research is invoked after Mudlet-only gameplay is activated."""


def check_dev_research_readiness(
    brain: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Inspect whether Phase 1 direct Telnet research may legally and safely start.
    Never includes password strings or secrets in its returned payload."""
    mud_cfg = resolve_mud_connection_config(brain.config, env=env)
    host = str(mud_cfg.get("mud_host") or "").strip()
    port = int(mud_cfg.get("mud_port") or 0)
    base: dict[str, Any] = {
        "ready": False,
        "reason": "unknown",
        "mud_host": host,
        "mud_port": port,
        "character_name": None,
        "has_credentials": False,
        "runtime_phase": getattr(brain, "runtime_phase", "mudlet_gameplay"),
        "mudlet_gameplay_locked": bool(brain.is_mudlet_gameplay_locked()),
        "active_transport": brain.active_transport_mode(),
    }
    if getattr(brain, "_simulation_isolated", False):
        base["reason"] = "simulation_isolated"
        return base
    if brain.is_mudlet_gameplay_locked():
        base["reason"] = "disabled_by_gameplay_mode"
        return base
    active = brain.active_transport_mode()
    if active in ("luasocket", "http"):
        base["reason"] = f"mudlet_bridge_active:{active}"
        return base
    if not host or not (1 <= port <= 65535):
        base["reason"] = "invalid_mud_endpoint"
        return base
    sess = getattr(brain, "session", None)
    if sess and sess.profile and sess.profile.name:
        base["character_name"] = str(sess.profile.name)
    has_creds = bool(sess and sess.credentials and sess.credentials.get_password_for_login())
    base["has_credentials"] = has_creds
    if not sess or not sess.profile or not str(sess.profile.name or "").strip():
        base["reason"] = "missing_session_profile"
        base["credentials_status"] = validate_startup_credentials(
            brain.config.profiles_path,
            brain.config.credentials_path,
            env_path=brain.config.env_file,
            env=env,
        )
        return base
    if is_placeholder_profile(sess.profile):
        base["reason"] = "placeholder_profile"
        return base
    if not has_creds:
        base["reason"] = "missing_credentials"
        base["credentials_status"] = validate_startup_credentials(
            brain.config.profiles_path,
            brain.config.credentials_path,
            env_path=brain.config.env_file,
            env=env,
        )
        return base
    base["ready"] = True
    base["reason"] = "ok"
    return base


def check_dev_research_readiness_nonmutating(
    *,
    db_path: Optional[str | Path] = None,
    profiles_path: str | Path = "dod_profiles.json",
    credentials_path: str | Path = "dod_local_credentials.json",
    character_id: Optional[str] = None,
    env_file: Optional[str | Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Read-only non-mutating preflight check that never creates or modifies SQLite."""
    cfg = BotConfig(
        env_file=str(env_file) if env_file else None,
        profiles_path=str(profiles_path),
        credentials_path=str(credentials_path),
    )
    resolved_db = resolve_db_path(cfg, env=env, explicit_db_path=db_path)
    db_info = inspect_sqlite_readonly(resolved_db)
    mud_cfg = resolve_mud_connection_config(cfg, env=env)
    host = str(mud_cfg.get("mud_host") or "").strip()
    port = int(mud_cfg.get("mud_port") or 0)
    locked = bool(db_info.get("mudlet_gameplay_locked", False)) if db_info.get("ok") else False

    if character_id == "research":
        sess = load_research_character_session(
            profiles_path,
            credentials_path,
            env_path=cfg.env_file,
            env=env,
        )
    else:
        sess = load_active_character_session(
            profiles_path,
            credentials_path,
            character_id=character_id,
            env_path=cfg.env_file,
            env=env,
        )

    char_name = str(sess.profile.name) if (sess and sess.profile and sess.profile.name) else None
    has_creds = bool(sess and sess.credentials and sess.credentials.get_password_for_login())
    reason = "ok"
    ready = False
    if db_info.get("exists") and not db_info.get("ok"):
        reason = f"db_{db_info.get('status', 'unavailable')}"
    elif locked:
        reason = "disabled_by_gameplay_mode"
    elif not host or not (1 <= port <= 65535):
        reason = "invalid_mud_endpoint"
    elif not sess or not sess.profile or not str(sess.profile.name or "").strip():
        reason = "missing_session_profile"
    elif is_placeholder_profile(sess.profile):
        reason = "placeholder_profile"
    elif not has_creds:
        reason = "missing_credentials"
    else:
        ready = True

    return {
        "ready": ready,
        "reason": reason,
        "mud_host": host,
        "mud_port": port,
        "character_name": char_name,
        "has_credentials": has_creds,
        "runtime_phase": "mudlet_gameplay" if locked else "mudlet_gameplay",
        "mudlet_gameplay_locked": locked,
        "active_transport": "none",
        "database": db_info,
    }


async def probe_tcp_endpoint(host: str, port: int, *, timeout_sec: float = 5.0) -> dict[str, Any]:
    """Perform a non-authenticated DNS + TCP reachability check without transmitting any bytes."""
    loop = asyncio.get_running_loop()
    dns_resolved = False
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, int(port), type=socket.SOCK_STREAM),
            timeout=max(0.5, float(timeout_sec)),
        )
        dns_resolved = bool(infos)
    except (asyncio.TimeoutError, TimeoutError):
        return {
            "reachable": False,
            "dns_resolved": False,
            "host": host,
            "port": int(port),
            "error": "dns_timeout",
        }
    except socket.gaierror as exc:
        return {
            "reachable": False,
            "dns_resolved": False,
            "host": host,
            "port": int(port),
            "error": f"dns_error:{exc.errno}",
        }

    t_conn = time.monotonic()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, int(port)),
            timeout=max(0.5, float(timeout_sec)),
        )
        latency_ms = round((time.monotonic() - t_conn) * 1000.0, 1)
        peer = writer.get_extra_info("peername")
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        _ = reader
        return {
            "reachable": True,
            "dns_resolved": dns_resolved,
            "host": host,
            "port": int(port),
            "resolved_port": int(peer[1]) if isinstance(peer, tuple) and len(peer) >= 2 else int(port),
            "latency_ms": latency_ms,
            "error": None,
        }
    except (asyncio.TimeoutError, TimeoutError):
        return {
            "reachable": False,
            "dns_resolved": dns_resolved,
            "host": host,
            "port": int(port),
            "error": "connect_timeout",
        }
    except socket.gaierror as exc:
        return {
            "reachable": False,
            "dns_resolved": False,
            "host": host,
            "port": int(port),
            "error": f"dns_error:{exc.errno}",
        }
    except OSError as exc:
        return {
            "reachable": False,
            "dns_resolved": dns_resolved,
            "host": host,
            "port": int(port),
            "error": f"os_error:{exc.errno or type(exc).__name__}",
        }


class DevTelnetResearchSession:
    """Persistent development-only direct Telnet research session wired into BotBrain.

    All inbound bytes and lines feed directly into `BotBrain.on_raw_telnet_bytes()` and
    `BotBrain.on_incoming_line()`. All outbound commands route exclusively through
    `BotBrain.gate.send()`.
    """

    def __init__(
        self,
        brain: Any,
        *,
        host: Optional[str] = None,
        port: Optional[int] = None,
        env: Optional[Mapping[str, str]] = None,
        auto_reconnect: bool = True,
        backoff_scale: float = 1.0,
        connect_timeout_sec: float = 10.0,
        login_timeout_sec: float = 30.0,
        prompt_flush_delay_sec: float = 0.08,
        fallback_flush_delay_sec: float = 0.25,
        session_id: Optional[str] = None,
    ) -> None:
        self.brain = brain
        mud_cfg = resolve_mud_connection_config(brain.config, env=env)
        self.host = str(host or mud_cfg["mud_host"]).strip()
        self.port = int(port if port is not None else mud_cfg["mud_port"])
        self._env = env
        self.auto_reconnect = bool(auto_reconnect)
        self.backoff_scale = max(0.0, float(backoff_scale))
        self.connect_timeout_sec = max(0.5, float(connect_timeout_sec))
        self.login_timeout_sec = max(0.5, float(login_timeout_sec))
        self.prompt_flush_delay_sec = max(0.02, float(prompt_flush_delay_sec))
        self.fallback_flush_delay_sec = max(self.prompt_flush_delay_sec, float(fallback_flush_delay_sec))
        self.session_id = session_id or f"devres_{uuid.uuid4().hex[:12]}"

        self.client: Optional[TelnetLineClient] = None
        self._disabled_by_gameplay: bool = bool(brain.is_mudlet_gameplay_locked())
        self._closing: bool = False
        self._reconnect_task: Optional[asyncio.Task[None]] = None
        self._connected_event = asyncio.Event()
        self.capture_id: Optional[str] = None
        self.disconnect_count: int = 0
        self.reconnect_count: int = 0
        self.commands_sent: int = 0
        self.lines_received: int = 0
        self.bytes_received: int = 0
        self.last_error: Optional[str] = None
        self._status: str = "disabled_by_gameplay_mode" if self._disabled_by_gameplay else "disconnected"

    @property
    def is_connected(self) -> bool:
        return bool(
            not self._disabled_by_gameplay
            and not self.brain.is_mudlet_gameplay_locked()
            and self.client is not None
            and self.client.is_connected()
        )

    @property
    def is_authenticated(self) -> bool:
        return bool(self.is_connected and self.brain.login.is_logged_in)

    def _assert_research_allowed(self) -> None:
        if self._disabled_by_gameplay or self.brain.is_mudlet_gameplay_locked():
            self._disabled_by_gameplay = True
            self._status = "disabled_by_gameplay_mode"
            raise ResearchTransportDisabledError(
                "Direct Telnet research transport is disabled because Mudlet-only gameplay mode is active."
            )
        if getattr(self.brain, "_simulation_isolated", False):
            raise RuntimeError("Direct Telnet research cannot run under simulation isolation.")
        active = self.brain.active_transport_mode()
        if active in ("luasocket", "http"):
            raise RuntimeError(f"simultaneous_transport_forbidden:mudlet_active:{active}")

    def _char_name(self) -> Optional[str]:
        sess = getattr(self.brain, "session", None)
        if sess and sess.profile and sess.profile.name:
            return str(sess.profile.name)
        return None

    def _scrub(self, text: str) -> str:
        secrets = self.brain._get_active_secrets() if hasattr(self.brain, "_get_active_secrets") else []
        return scrub_log_text(text, extra_secrets=secrets)

    def _sync_session_row(self, *, status: Optional[str] = None, mark_authenticated: bool = False, mark_ended: bool = False) -> None:
        if status is not None:
            self._status = status
        hrep = self.brain.db.get_hlist_completeness_report(include_missing_limit=1)
        self.brain.db.update_research_session(
            self.session_id,
            status=self._status,
            char_name=self._char_name(),
            disconnect_count=self.disconnect_count,
            reconnect_count=self.reconnect_count,
            commands_sent=self.commands_sent,
            lines_received=self.lines_received,
            bytes_received=self.bytes_received,
            hlist_acquired_count=int(hrep.get("acquired_count", 0)),
            hlist_expected_total=int(hrep.get("expected_total", 0)),
            capture_id=self.capture_id,
            last_error=self._scrub(self.last_error) if self.last_error else None,
            mark_authenticated=mark_authenticated,
            mark_ended=mark_ended,
        )

    def _on_raw_bytes(self, chunk: bytes) -> None:
        self.bytes_received += len(chunk)
        # Never forward raw secret password echoes without letting BotBrain handle scrubbing;
        # TelnetLineClient negotiates WILL ECHO during password entry so servers suppress echo.
        self.brain.on_raw_telnet_bytes(chunk)

    def _on_line(self, raw_ansi: str, plain: str, is_prompt_hint: bool) -> None:
        self.lines_received += 1
        self.brain.on_incoming_line(raw_ansi, plain, is_prompt_hint=is_prompt_hint)

    def _on_disconnect(self, reason: str) -> None:
        self._connected_event.clear()
        try:
            locked = self.brain.is_mudlet_gameplay_locked()
        except Exception:
            # Event-loop teardown after DB close
            return
        if self._closing or self._disabled_by_gameplay or locked:
            self._sync_session_row(
                status="disabled_by_gameplay_mode" if (self._disabled_by_gameplay or locked) else "closed",
                mark_ended=True,
            )
            return
        self.disconnect_count += 1
        self.last_error = f"disconnected:{reason}"
        info = self.brain.login.on_mud_disconnected(reason)
        if info.get("normal_quit"):
            self._sync_session_row(status="closed", mark_ended=True)
            return
        if (
            not self.auto_reconnect
            or not info.get("should_reconnect")
            or self.brain.kill_switch_active
            or self.brain.login.state in (LoginState.ERROR_UNKNOWN_SCREEN, LoginState.ERROR_RECONNECT_EXHAUSTED)
        ):
            self._sync_session_row(status="disconnected", mark_ended=True)
            return
        backoff = float(info.get("backoff_sec", 2.0)) * self.backoff_scale
        self._sync_session_row(status="reconnecting")
        try:
            loop = asyncio.get_running_loop()
            if self._reconnect_task is None or self._reconnect_task.done():
                self._reconnect_task = loop.create_task(self._reconnect_after(backoff))
        except RuntimeError:
            pass

    async def _reconnect_after(self, delay_sec: float) -> None:
        try:
            if delay_sec > 0:
                await asyncio.sleep(delay_sec)
            if self._closing or self._disabled_by_gameplay or self.brain.is_mudlet_gameplay_locked() or self.brain.kill_switch_active:
                return
            self.brain.detach_dev_research_telnet(reason="reconnecting")
            self.client = None
            res = await self._open_and_login(is_reconnect=True)
            if not res.get("authenticated") and not self._closing and not self._disabled_by_gameplay and not self.brain.is_mudlet_gameplay_locked():
                self._on_disconnect(str(res.get("error") or "reconnect_failed"))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.last_error = f"reconnect_error:{type(exc).__name__}"
            self._sync_session_row(status="disconnected")

    def on_botstop(self, reason: str) -> None:
        """Halt reconnect attempts immediately when `#botstop` is engaged."""
        if not self.last_error or reason.startswith("user") or "botstop" in reason.lower():
            self.last_error = f"botstop:{reason}"
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
        self._sync_session_row(status="botstop")

    async def on_disabled_by_gameplay_mode(self, reason: str) -> bool:
        """Force-close the direct Telnet research connection when Phase 2 activates."""
        self._disabled_by_gameplay = True
        self._closing = True
        self.last_error = f"disabled_by_gameplay_mode:{reason}"
        was_connected = False
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
        self._reconnect_task = None
        if self.client is not None:
            was_connected = self.client.is_connected()
            await self.client.close(reason=f"transition_to_mudlet_gameplay:{reason}", notify_disconnect=False)
            self.client = None
        self._connected_event.clear()
        if self.brain.db.get_research_session(self.session_id) is not None:
            self._sync_session_row(status="disabled_by_gameplay_mode", mark_ended=True)
        return was_connected

    async def connect_and_authenticate(
        self, *, login_timeout_sec: Optional[float] = None
    ) -> dict[str, Any]:
        """Connect directly via Telnet in Phase 1 and authenticate using LoginManager + CommandGate."""
        self._assert_research_allowed()
        readiness = check_dev_research_readiness(self.brain, env=self._env)
        if not readiness["ready"]:
            self.last_error = str(readiness["reason"])
            st_val = (
                "disabled_by_gameplay_mode"
                if readiness["reason"] == "disabled_by_gameplay_mode"
                else "config_missing"
            )
            self.brain.db.start_research_session(
                self.session_id,
                host=self.host,
                port=self.port,
                char_name=readiness.get("character_name"),
                status=st_val,
                last_error=self.last_error,
            )
            self._sync_session_row(status=st_val, mark_ended=True)
            return {
                "connected": False,
                "authenticated": False,
                "session_id": self.session_id,
                "status": st_val,
                "error": readiness["reason"],
                "readiness": readiness,
            }

        self._closing = False
        self.brain.db.start_research_session(
            self.session_id,
            host=self.host,
            port=self.port,
            char_name=readiness["character_name"],
            status="connecting",
        )
        return await self._open_and_login(
            is_reconnect=False,
            timeout_override=login_timeout_sec,
        )

    def adopt_authenticated_client(
        self,
        client: TelnetLineClient,
        *,
        capture_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Bind an already-authenticated TelnetLineClient (from character creation) without quitting."""
        self._assert_research_allowed()
        if not client.is_connected() or not self.brain.login.is_logged_in:
            return {
                "connected": bool(client.is_connected()),
                "authenticated": bool(self.brain.login.is_logged_in),
                "session_id": self.session_id,
                "status": "auth_failed",
                "error": "client_not_ready_for_handoff",
            }
        readiness = check_dev_research_readiness(self.brain, env=self._env)
        client._on_line = self._on_line
        client._on_raw_bytes = self._on_raw_bytes
        client._on_disconnect = self._on_disconnect
        self.client = client
        self._closing = False
        self.last_error = None
        self.brain.attach_dev_research_telnet(client, research_session=self)
        self._connected_event.set()
        self.capture_id = capture_id or self.brain.ensure_live_capture_started(
            label=f"dev_research_{self.session_id}",
            source="dev_telnet_research",
        )
        self.brain.db.start_research_session(
            self.session_id,
            host=self.host,
            port=self.port,
            char_name=readiness.get("character_name") or self._char_name(),
            status="active",
            capture_id=self.capture_id,
        )
        self._sync_session_row(status="active", mark_authenticated=True)
        return {
            "connected": True,
            "authenticated": True,
            "session_id": self.session_id,
            "status": "active",
            "capture_id": self.capture_id,
            "error": None,
        }

    async def _open_and_login(
        self, *, is_reconnect: bool, timeout_override: Optional[float] = None
    ) -> dict[str, Any]:
        self._assert_research_allowed()
        timeout = float(timeout_override if timeout_override is not None else self.login_timeout_sec)
        client = TelnetLineClient(
            host=self.host,
            port=self.port,
            on_line=self._on_line,
            on_raw_bytes=self._on_raw_bytes,
            on_disconnect=self._on_disconnect,
            prompt_flush_delay_sec=self.prompt_flush_delay_sec,
            fallback_flush_delay_sec=self.fallback_flush_delay_sec,
            connect_timeout_sec=self.connect_timeout_sec,
        )
        self.client = client
        self.brain.attach_dev_research_telnet(client, research_session=self)
        if is_reconnect:
            self.brain.login.on_mud_reconnected()
        else:
            self.brain.login.state = LoginState.WAIT_NAME
            self.brain.login._world_prompt_seen = False
            self.brain.login._logged_in_event.clear()
            self.brain.login.quit_requested = False
            self.brain.login.last_error = None
        # Keep #botstop active if explicitly triggered; otherwise allow CommandGate for login/research
        if not getattr(self.brain, "_user_botstop_tripped", False):
            self.brain.kill_switch_active = False
        self.capture_id = self.brain.ensure_live_capture_started(
            label=f"dev_research_{self.session_id}",
            source="dev_telnet_research",
        )
        self._sync_session_row(status="authenticating" if not is_reconnect else "reconnecting")
        try:
            await client.connect()
        except (asyncio.TimeoutError, TimeoutError):
            self.last_error = "connect_timeout"
            self.brain.detach_dev_research_telnet(reason="connect_timeout")
            self.client = None
            self._sync_session_row(status="network_unreachable", mark_ended=(not is_reconnect))
            return {"connected": False, "authenticated": False, "session_id": self.session_id, "status": "network_unreachable", "error": self.last_error}
        except OSError as exc:
            self.last_error = f"connect_error:{exc.errno or type(exc).__name__}"
            self.brain.detach_dev_research_telnet(reason=self.last_error)
            self.client = None
            self._sync_session_row(status="network_unreachable", mark_ended=(not is_reconnect))
            return {"connected": False, "authenticated": False, "session_id": self.session_id, "status": "network_unreachable", "error": self.last_error}

        self._connected_event.set()
        # Wait until LoginManager reaches LOGGED_IN, hits ERROR_UNKNOWN_SCREEN/botstop, or times out
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if self.brain.login.is_logged_in:
                self.last_error = None
                if is_reconnect:
                    self.reconnect_count += 1
                self._sync_session_row(status="active", mark_authenticated=True)
                return {
                    "connected": True,
                    "authenticated": True,
                    "session_id": self.session_id,
                    "status": "active",
                    "capture_id": self.capture_id,
                    "error": None,
                }
            if self.brain.login.state in (LoginState.ERROR_UNKNOWN_SCREEN, LoginState.ERROR_RECONNECT_EXHAUSTED):
                self.last_error = self._scrub(str(self.brain.login.last_error or self.brain.login.state.value))
                await self.close(reason="auth_failed", send_quit=False, final_status="auth_failed")
                return {
                    "connected": False,
                    "authenticated": False,
                    "session_id": self.session_id,
                    "status": "auth_failed",
                    "error": self.last_error,
                }
            if self._disabled_by_gameplay or self.brain.is_mudlet_gameplay_locked():
                raise ResearchTransportDisabledError("Transitioned to Mudlet-only gameplay mode during login.")
            if not client.is_connected():
                self.last_error = f"disconnected_during_login:{client.last_disconnect_reason or 'eof'}"
                return {
                    "connected": False,
                    "authenticated": False,
                    "session_id": self.session_id,
                    "status": "auth_failed",
                    "error": self.last_error,
                }
            await asyncio.sleep(0.02)

        self.last_error = f"login_timeout_in_state:{self.brain.login.state.value}"
        await self.close(reason="login_timeout", send_quit=False, final_status="auth_failed")
        return {
            "connected": False,
            "authenticated": False,
            "session_id": self.session_id,
            "status": "auth_failed",
            "error": self.last_error,
        }

    async def send_research_command(
        self,
        command: str,
        *,
        cooldown_key: Optional[str] = None,
        respect_cooldown: bool = True,
        allow_empty: bool = False,
        record_world_response: bool = True,
    ) -> dict[str, Any]:
        """Issue one research command strictly through BotBrain's CommandGate."""
        self._assert_research_allowed()
        if self.brain.kill_switch_active:
            raise FailedActionError("failed_action: kill switch (#botstop) active")
        if not self.is_connected:
            raise ConnectionError("Direct Telnet research session is not connected")
        if not self.brain.login.is_logged_in:
            raise RuntimeError("Direct Telnet research session is not authenticated")
        if self.brain.active_transport_mode() != "dev_telnet_research":
            raise RuntimeError(
                f"Expected exclusive 'dev_telnet_research' transport, got {self.brain.active_transport_mode()!r}"
            )
        ck = cooldown_key or f"dev_research:{command.strip().lower()[:40]}"
        command_base = command.strip().split(maxsplit=1)[0].lower() if command.strip() else ""
        # Explicitly requested safe inspections may bypass WorldIntelligence's
        # same-state redundancy heuristic: a read-only weather/time/status query
        # can still provide new evidence even when the character state is unchanged.
        # Cooldowns, repeat limits, transport exclusivity, and CommandGate pacing
        # remain enforced; all other commands retain the normal redundancy gate.
        research_log_as = command if command_base in DEFAULT_SAFE_INSPECT_COMMANDS else None
        res = await self.brain.gate.send(
            command,
            cooldown_key=ck,
            respect_cooldown=respect_cooldown,
            allow_empty=allow_empty,
            log_as=research_log_as,
        )
        self.commands_sent += 1
        raw_lines = [self._scrub(l) for l in (res.lines or [])]
        plain_lines = [strip_ansi(l) for l in raw_lines]
        if record_world_response and raw_lines:
            self.brain.record_world_command_response(command, raw_lines, provenance="live_observation")
        self._sync_session_row()
        return {
            "command": command,
            "outcome": str(res.outcome),
            "raw_lines": raw_lines,
            "plain_lines": plain_lines,
            "line_count": len(raw_lines),
            "provenance": "live_observation" if raw_lines else "unverified",
            "transport": "dev_telnet_research",
        }

    async def run_hlist_crawl(
        self,
        *,
        max_level: Optional[int] = None,
        refresh_hlist: bool = False,
        max_fetches: Optional[int] = None,
    ) -> dict[str, Any]:
        """Acquire and permanently archive HLIST entries via MasterCrawler over the live session."""
        self._assert_research_allowed()
        if not self.is_authenticated:
            raise RuntimeError("Cannot crawl HLIST before direct Telnet authentication completes")
        report = await self.brain.crawler.crawl_hlist_complete(
            max_level=max_level,
            refresh_hlist=refresh_hlist,
            max_fetches=max_fetches,
            char_name=self._char_name(),
        )
        self._sync_session_row()
        return report

    async def inspect_world(
        self,
        commands: tuple[str, ...] = DEFAULT_SAFE_INSPECT_COMMANDS,
        *,
        index_after: bool = True,
    ) -> dict[str, Any]:
        """Run safe read-only discovery commands through CommandGate and persist captures."""
        self._assert_research_allowed()
        results: list[dict[str, Any]] = []
        for cmd in commands:
            if self.brain.kill_switch_active or not self.is_authenticated or self._disabled_by_gameplay:
                break
            try:
                out = await self.send_research_command(cmd, cooldown_key=f"dev_inspect:{cmd.lower()}")
                raw_block = "\n".join(out["raw_lines"])
                plain_block = "\n".join(out["plain_lines"])
                if out["raw_lines"]:
                    self.brain.db.save_command_capture(cmd, raw_block, plain_block)
                results.append(out)
            except FailedActionError as exc:
                results.append({"command": cmd, "outcome": "blocked", "error": str(exc), "raw_lines": [], "plain_lines": [], "provenance": "unverified"})
        if index_after and hasattr(self.brain, "world_intel"):
            self.brain.world_intel.index_all_help_topics(incremental=True)
            self.brain.world_intel.ingest_structured_tables()
            self.brain.world_intel.reconcile_maps_with_live_rooms()
        return {
            "session_id": self.session_id,
            "commands_executed": len(results),
            "results": results,
        }

    async def run_experiment(
        self,
        *,
        title: str,
        hypothesis: str,
        commands: list[str],
        protocol: Optional[dict[str, Any]] = None,
        variables: Optional[dict[str, Any]] = None,
        evaluator: Optional[Callable[[list[dict[str, Any]]], dict[str, Any]]] = None,
        uncertainty_notes: str = "",
        provenance: str = "live_observation",
        respect_cooldown: bool = True,
    ) -> dict[str, Any]:
        """Execute a controlled live experiment strictly over the authenticated direct Telnet
        session via CommandGate and persist protocol, variables, observations, and findings."""
        if provenance not in VALID_RESEARCH_EVIDENCE_PROVENANCES:
            raise ValueError(
                f"Forbidden experiment provenance {provenance!r}; synthetic/simulated data cannot be logged as research evidence."
            )
        self._assert_research_allowed()
        if not self.is_authenticated:
            raise RuntimeError("Direct Telnet research session must be authenticated to run live experiments")
        exp_id = f"exp_{uuid.uuid4().hex[:12]}"
        self.brain.db.record_research_experiment(
            exp_id,
            session_id=self.session_id,
            title=title,
            hypothesis=hypothesis,
            protocol=protocol or {"transport": "dev_telnet_research", "command_gate": True},
            variables=variables or {},
            commands=commands,
            raw_observations=[],
            status="running",
            provenance="unverified",
            confidence=0.0,
            uncertainty_notes=uncertainty_notes,
            completed=False,
        )
        observations: list[dict[str, Any]] = []
        status = "completed"
        for idx, cmd in enumerate(commands):
            if self.brain.kill_switch_active or self._disabled_by_gameplay:
                status = "aborted"
                break
            try:
                obs = await self.send_research_command(
                    cmd,
                    cooldown_key=f"dev_exp:{exp_id}:{idx}:{cmd.strip().lower()[:24]}",
                    respect_cooldown=respect_cooldown,
                )
                observations.append(obs)
            except FailedActionError as exc:
                observations.append({"command": cmd, "outcome": "blocked", "error": str(exc), "raw_lines": [], "plain_lines": [], "provenance": "unverified"})
                status = "blocked"
                break
            except Exception as exc:
                observations.append({"command": cmd, "outcome": "error", "error": self._scrub(str(exc)), "raw_lines": [], "plain_lines": [], "provenance": "unverified"})
                status = "failed"
                break

        has_live_reply = any(bool(o.get("raw_lines")) for o in observations)
        eff_prov = provenance if has_live_reply else "unverified"
        confidence = 0.85 if (status == "completed" and has_live_reply) else 0.0
        result_summary = f"Executed {len(observations)}/{len(commands)} command(s); status={status}."
        validated_discoveries: list[dict[str, Any]] = []
        final_uncertainty = uncertainty_notes
        if evaluator is not None and observations:
            eval_out = evaluator(observations) or {}
            if "result_summary" in eval_out:
                result_summary = str(eval_out["result_summary"])
            if "confidence" in eval_out:
                confidence = float(eval_out["confidence"])
            if "uncertainty_notes" in eval_out:
                final_uncertainty = str(eval_out["uncertainty_notes"])
            if "provenance" in eval_out:
                cand_p = str(eval_out["provenance"])
                if cand_p not in VALID_RESEARCH_EVIDENCE_PROVENANCES:
                    raise ValueError(f"Evaluator returned forbidden provenance: {cand_p!r}")
                eff_prov = cand_p if has_live_reply else "unverified"
            for disc in eval_out.get("validated_discoveries") or []:
                validated_discoveries.append(dict(disc))
                if has_live_reply and hasattr(self.brain, "world_intel"):
                    et = str(disc.get("entity_type") or "mechanic")
                    en = str(disc.get("entity_name") or title)
                    fn = str(disc.get("field_name") or "finding")
                    val = disc.get("value")
                    if val is not None:
                        self.brain.world_intel.record_fact(
                            et,
                            en,
                            fn,
                            val,
                            source=f"experiment:{exp_id}",
                            provenance=eff_prov if eff_prov != "unverified" else "live_observation",
                            confidence=confidence,
                        )

        self.brain.db.record_research_experiment(
            exp_id,
            session_id=self.session_id,
            title=title,
            hypothesis=hypothesis,
            protocol=protocol or {"transport": "dev_telnet_research", "command_gate": True},
            variables=variables or {},
            commands=commands,
            raw_observations=observations,
            result_summary=result_summary,
            status=status,
            provenance=eff_prov,
            confidence=confidence,
            uncertainty_notes=final_uncertainty,
            validated_discoveries=validated_discoveries,
            completed=True,
        )
        return self.brain.db.get_research_experiment(exp_id) or {"experiment_id": exp_id, "status": status}

    async def verify_cartobot_claims_live(
        self,
        *,
        vnums: Optional[list[int]] = None,
        area_name: Optional[str] = None,
        max_rooms: int = 8,
    ) -> dict[str, Any]:
        """Verify Cartobot room & exit claims through CommandGate on live Telnet session."""
        self._assert_research_allowed()
        if not self.is_authenticated:
            raise RuntimeError("Direct Telnet research session must be authenticated to verify Cartobot claims")

        target_vnums = {int(v) for v in (vnums or []) if v is not None}
        cb_rooms = self.brain.db.list_cartobot_rooms(area=area_name)
        if target_vnums:
            cb_rooms = [r for r in cb_rooms if int(r["vnum"]) in target_vnums]
        cb_by_vnum = {int(r["vnum"]): r for r in cb_rooms}

        verified_rooms: list[int] = []
        confirmed_exits: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []

        # Start with live inspection of current room via CommandGate
        obs_look = await self.send_research_command(
            "look",
            cooldown_key="dev_cartobot_verify:look",
            respect_cooldown=False,
        )
        observations.append(obs_look)
        if hasattr(self.brain, "mapper") and self.brain.mapper is not None:
            try:
                await self.brain.mapper.sync_current_room()
            except Exception:
                pass

        st = self.brain.db.get_character_state()
        cur_rk = st.get("room_key")
        cur_vnum = st.get("room_vnum")
        checked = 0

        if cur_vnum is not None and int(cur_vnum) in cb_by_vnum and checked < max(1, int(max_rooms)):
            v_int = int(cur_vnum)
            checked += 1
            cb_r = cb_by_vnum[v_int]
            local_r = self.brain.db.get_room(str(cur_rk)) if cur_rk else None
            l_title = str((local_r or {}).get("title") or st.get("room_title") or "").strip()
            l_area = str((local_r or {}).get("area") or st.get("room_area") or "").strip()
            c_title = str(cb_r.get("name") or "").strip()
            c_area = str(cb_r.get("area") or "").strip()

            title_ok = l_title.lower() == c_title.lower()
            area_ok = l_area.lower() == c_area.lower()
            if title_ok and area_ok:
                self.brain.db.conn.execute(
                    "UPDATE cartobot_rooms SET reconciled_status = 'verified_live' WHERE vnum = ?",
                    (v_int,),
                )
                self.brain.db.conn.commit()
                verified_rooms.append(v_int)
            else:
                if not title_ok:
                    self.brain.db.upsert_cartobot_discrepancy(
                        discrepancy_id=f"title_mismatch:{v_int}",
                        category="title_mismatch",
                        vnum=v_int,
                        room_key=cur_rk,
                        local_value=l_title,
                        cartobot_value=c_title,
                        resolution_status="verified_local",
                        evidence_raw="\n".join(obs_look.get("plain_lines") or [])[:500],
                        commit=True,
                    )
                    conflicts.append({"vnum": v_int, "category": "title_mismatch", "local": l_title, "cartobot": c_title})
                if not area_ok:
                    self.brain.db.upsert_cartobot_discrepancy(
                        discrepancy_id=f"area_mismatch:{v_int}",
                        category="area_mismatch",
                        vnum=v_int,
                        room_key=cur_rk,
                        local_value=l_area,
                        cartobot_value=c_area,
                        resolution_status="verified_local",
                        evidence_raw="\n".join(obs_look.get("plain_lines") or [])[:500],
                        commit=True,
                    )
                    conflicts.append({"vnum": v_int, "category": "area_mismatch", "local": l_area, "cartobot": c_area})

            # Probe up to `max_rooms - checked` adjacent exits claimed by Cartobot
            cb_exits = self.brain.db.list_cartobot_exits(from_vnum=v_int)
            local_exits = {
                str(ex.get("direction") or "").lower(): ex
                for ex in (self.brain.db.get_room_exits(str(cur_rk)) if cur_rk else [])
            }
            for ce in cb_exits:
                if checked >= max(1, int(max_rooms)):
                    break
                d_low = str(ce.get("direction") or "").strip().lower()
                if not d_low or int(ce.get("is_locked") or 0) == 1:
                    continue
                if d_low in local_exits and int(local_exits[d_low].get("verified") or 0) == 1:
                    l_to = local_exits[d_low].get("to_vnum")
                    c_to = ce.get("to_vnum")
                    if c_to is not None and l_to is not None and int(l_to) == int(c_to):
                        self.brain.db.upsert_cartobot_exit(
                            from_vnum=v_int,
                            direction=d_low,
                            to_vnum=int(c_to),
                            is_locked=bool(ce.get("is_locked")),
                            is_incomplete=bool(ce.get("is_incomplete")),
                            raw_token=str(ce.get("raw_token") or ""),
                            conflict_status="verified_match",
                            local_verified=True,
                            commit=True,
                        )
                        confirmed_exits.append({"from_vnum": v_int, "direction": d_low, "to_vnum": int(c_to)})
                    elif c_to is not None and l_to is not None and int(l_to) != int(c_to):
                        self.brain.db.upsert_cartobot_exit(
                            from_vnum=v_int,
                            direction=d_low,
                            to_vnum=int(c_to),
                            is_locked=bool(ce.get("is_locked")),
                            is_incomplete=bool(ce.get("is_incomplete")),
                            raw_token=str(ce.get("raw_token") or ""),
                            conflict_status="confirmed_conflict",
                            local_verified=True,
                            commit=True,
                        )
                        self.brain.db.resolve_cartobot_discrepancy(
                            f"exit_conflict:{v_int}:{d_low}",
                            resolution_status="verified_local",
                            evidence_raw=f"live verified={l_to} vs cartobot={c_to}",
                        )
                        conflicts.append({"from_vnum": v_int, "direction": d_low, "local_to": l_to, "cartobot_to": c_to})
                    continue

                # Probe unverified adjacent Cartobot direction via CommandGate
                obs_move = await self.send_research_command(
                    d_low,
                    cooldown_key=f"dev_cartobot_verify:move:{v_int}:{d_low}",
                    respect_cooldown=False,
                )
                observations.append(obs_move)
                checked += 1
                if hasattr(self.brain, "mapper") and self.brain.mapper is not None:
                    try:
                        await self.brain.mapper.sync_current_room()
                    except Exception:
                        pass
                after_st = self.brain.db.get_character_state()
                new_vnum = after_st.get("room_vnum")
                c_to = ce.get("to_vnum")
                if new_vnum is not None and int(new_vnum) != v_int:
                    match = c_to is None or int(new_vnum) == int(c_to)
                    status_ex = "verified_match" if match else "confirmed_conflict"
                    self.brain.db.upsert_cartobot_exit(
                        from_vnum=v_int,
                        direction=d_low,
                        to_vnum=int(new_vnum),
                        is_locked=False,
                        is_incomplete=False,
                        raw_token=str(ce.get("raw_token") or ""),
                        conflict_status=status_ex,
                        local_verified=True,
                        commit=True,
                    )
                    if match:
                        confirmed_exits.append({"from_vnum": v_int, "direction": d_low, "to_vnum": int(new_vnum)})
                        self.brain.db.resolve_cartobot_discrepancy(
                            f"missing_local_exit:{v_int}:{d_low}",
                            resolution_status="verified_cartobot",
                            evidence_raw=f"live move {d_low} -> #{new_vnum}",
                        )
                    else:
                        conflicts.append({"from_vnum": v_int, "direction": d_low, "local_to": int(new_vnum), "cartobot_to": c_to})
                        self.brain.db.resolve_cartobot_discrepancy(
                            f"exit_conflict:{v_int}:{d_low}",
                            resolution_status="verified_local",
                            evidence_raw=f"live move {d_low} -> #{new_vnum} != cartobot #{c_to}",
                        )
                    # Return cleanly if opposite direction exists
                    from dod_bot_pkg.mapper import OPPOSITE_DIR

                    opp = OPPOSITE_DIR.get(d_low)
                    if opp:
                        await self.send_research_command(
                            opp,
                            cooldown_key=f"dev_cartobot_verify:ret:{v_int}:{opp}",
                            respect_cooldown=False,
                        )
                        if hasattr(self.brain, "mapper") and self.brain.mapper is not None:
                            try:
                                await self.brain.mapper.sync_current_room()
                            except Exception:
                                pass

        unresolved = self.brain.db.list_cartobot_discrepancies(status="open", limit=200)
        return {
            "checked_rooms": checked,
            "verified_rooms": verified_rooms,
            "confirmed_exits": confirmed_exits,
            "conflicts": conflicts,
            "unresolved_open_count": len(unresolved),
            "observations": observations,
        }

    async def transition_to_mudlet_gameplay(
        self, *, reason: str = "autonomous_gameplay_enabled"
    ) -> dict[str, Any]:
        """Execute the explicit Phase 1 -> Phase 2 handoff to Mudlet-only autonomous gameplay."""
        return await self.brain.activate_mudlet_gameplay_mode(reason=reason)

    async def wait_for_reconnect(self, *, timeout_sec: float = 10.0) -> bool:
        """Await completion of an in-flight reconnect + re-authentication cycle."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.1, float(timeout_sec))
        while loop.time() < deadline:
            task_done = self._reconnect_task is None or self._reconnect_task.done()
            if self.is_authenticated and task_done:
                return True
            if self._closing or self._disabled_by_gameplay or self._status in ("disconnected", "auth_failed", "closed", "botstop", "disabled_by_gameplay_mode"):
                if task_done:
                    return False
            await asyncio.sleep(0.02)
        return self.is_authenticated

    async def close(
        self,
        *,
        reason: str = "closed",
        send_quit: bool = False,
        final_status: str = "closed",
    ) -> None:
        """Cleanly shut down the development-only direct Telnet research session."""
        self._closing = True
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
        self._reconnect_task = None
        if send_quit and self.is_authenticated and not self.brain.kill_switch_active:
            try:
                await self.brain.login.send_quit()
            except Exception:
                pass
        if self.client is not None:
            await self.client.close(reason=reason, notify_disconnect=False)
            self.client = None
        self._connected_event.clear()
        self.brain.detach_dev_research_telnet(reason=reason)
        if self.brain.db.get_research_session(self.session_id) is not None:
            self._sync_session_row(status=final_status, mark_ended=True)


async def auto_start_dev_research(
    brain: Any,
    *,
    inspect_commands: tuple[str, ...] = DEFAULT_SAFE_INSPECT_COMMANDS,
    crawl_hlist: bool = False,
    max_hlist_fetches: Optional[int] = None,
    connect_timeout_sec: float = 10.0,
    login_timeout_sec: float = 30.0,
    close_when_done: bool = True,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Automatically begin Phase 1 live research when valid config and network exist.
    Returns a precise, secret-free diagnostic report when blocked or complete."""
    readiness = check_dev_research_readiness(brain, env=env)
    tcp = await probe_tcp_endpoint(readiness["mud_host"], readiness["mud_port"], timeout_sec=connect_timeout_sec) if readiness["mud_host"] and readiness["mud_port"] else {"reachable": False, "error": "invalid_mud_endpoint"}
    if not readiness["ready"]:
        return {
            "started": False,
            "connected": False,
            "authenticated": False,
            "reason": readiness["reason"],
            "readiness": readiness,
            "tcp_probe": tcp,
            "hlist_completeness": brain.db.get_hlist_completeness_report(include_missing_limit=10),
        }
    if not tcp.get("reachable"):
        return {
            "started": False,
            "connected": False,
            "authenticated": False,
            "reason": str(tcp.get("error") or "network_unreachable"),
            "readiness": readiness,
            "tcp_probe": tcp,
            "hlist_completeness": brain.db.get_hlist_completeness_report(include_missing_limit=10),
        }
    session = DevTelnetResearchSession(
        brain,
        host=readiness["mud_host"],
        port=readiness["mud_port"],
        env=env,
        connect_timeout_sec=connect_timeout_sec,
        login_timeout_sec=login_timeout_sec,
    )
    auth = await session.connect_and_authenticate(login_timeout_sec=login_timeout_sec)
    if not auth.get("authenticated"):
        return {
            "started": True,
            "connected": bool(auth.get("connected")),
            "authenticated": False,
            "session_id": session.session_id,
            "reason": str(auth.get("error") or "auth_failed"),
            "readiness": readiness,
            "tcp_probe": tcp,
            "hlist_completeness": brain.db.get_hlist_completeness_report(include_missing_limit=10),
        }
    inspect_out: Optional[dict[str, Any]] = None
    hlist_out: Optional[dict[str, Any]] = None
    try:
        if inspect_commands:
            inspect_out = await session.inspect_world(commands=inspect_commands)
        if crawl_hlist:
            hlist_out = await session.run_hlist_crawl(max_fetches=max_hlist_fetches)
    finally:
        if close_when_done:
            await session.close(reason="auto_research_complete", send_quit=True)
    return {
        "started": True,
        "connected": True,
        "authenticated": True,
        "session_id": session.session_id,
        "reason": "ok",
        "readiness": readiness,
        "tcp_probe": tcp,
        "inspection": inspect_out,
        "hlist_completeness": hlist_out or brain.db.get_hlist_completeness_report(include_missing_limit=10),
    }


async def auto_start_research_progression(
    brain: Any,
    *,
    max_cycles: int = 25,
    max_duration_sec: float = 300.0,
    target_level: int = 100,
    crawl_hlist_if_empty: bool = True,
    max_hlist_fetches: Optional[int] = 10,
    connect_timeout_sec: float = 10.0,
    login_timeout_sec: float = 30.0,
    close_when_done: bool = True,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Connect in Phase 1 and execute the autonomous research progression controller when ready."""
    from dod_bot_pkg.research_progression import (
        ResearchProgressionController,
        build_saved_progress_report,
    )

    readiness = check_dev_research_readiness(brain, env=env)
    tcp = (
        await probe_tcp_endpoint(readiness["mud_host"], readiness["mud_port"], timeout_sec=connect_timeout_sec)
        if readiness["mud_host"] and readiness["mud_port"]
        else {"reachable": False, "error": "invalid_mud_endpoint"}
    )
    if not readiness["ready"]:
        return {
            "started": False,
            "connected": False,
            "authenticated": False,
            "reason": readiness["reason"],
            "readiness": readiness,
            "tcp_probe": tcp,
            "saved_report": build_saved_progress_report(brain.db, readiness.get("character_name")),
        }
    if not tcp.get("reachable"):
        return {
            "started": False,
            "connected": False,
            "authenticated": False,
            "reason": str(tcp.get("error") or "network_unreachable"),
            "readiness": readiness,
            "tcp_probe": tcp,
            "saved_report": build_saved_progress_report(brain.db, readiness.get("character_name")),
        }
    session = DevTelnetResearchSession(
        brain,
        host=readiness["mud_host"],
        port=readiness["mud_port"],
        env=env,
        connect_timeout_sec=connect_timeout_sec,
        login_timeout_sec=login_timeout_sec,
    )
    auth = await session.connect_and_authenticate(login_timeout_sec=login_timeout_sec)
    if not auth.get("authenticated"):
        return {
            "started": True,
            "connected": bool(auth.get("connected")),
            "authenticated": False,
            "session_id": session.session_id,
            "reason": str(auth.get("error") or "auth_failed"),
            "readiness": readiness,
            "tcp_probe": tcp,
        }
    controller = ResearchProgressionController(brain, session, target_level=target_level)
    try:
        init_res = await controller.initialize_character(
            crawl_hlist_if_empty=crawl_hlist_if_empty,
            max_hlist_fetches=max_hlist_fetches,
        )
        loop_res = await controller.run_progression_loop(
            max_cycles=max_cycles,
            max_duration_sec=max_duration_sec,
            target_level=target_level,
        )
    finally:
        if close_when_done:
            await session.close(reason="auto_progression_complete", send_quit=True)
    return {
        "started": True,
        "connected": True,
        "authenticated": True,
        "session_id": session.session_id,
        "reason": "ok",
        "readiness": readiness,
        "tcp_probe": tcp,
        "initialization": {
            "char_name": init_res["char_name"],
            "commands_executed": init_res["commands_executed"],
        },
        "progression": loop_res,
    }


def load_explicit_dev_research_session(
    brain: Any,
    *,
    character_id: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Any]:
    """Explicitly resolve either a named profile or the dedicated `research_character` without silent substitution."""
    from dod_bot_pkg.config import (
        load_active_character_session,
        load_research_character_session,
    )

    if character_id == "research":
        sess = load_research_character_session(
            brain.config.profiles_path,
            brain.config.credentials_path,
            env_path=brain.config.env_file,
            env=env,
        )
        if sess is not None:
            brain.use_character_session(sess)
        return sess
    if character_id:
        sess = load_active_character_session(
            brain.config.profiles_path,
            brain.config.credentials_path,
            character_id=character_id,
            env_path=brain.config.env_file,
            env=env,
        )
        if sess is not None:
            brain.use_character_session(sess)
        return sess
    return getattr(brain, "session", None)


async def ensure_research_character_and_run(
    brain: Any,
    *,
    preferred_name: Optional[str] = None,
    sex: str = "M",
    force_new: bool = False,
    max_rerolls: int = 18,
    crawl_hlist: bool = True,
    max_hlist_fetches: Optional[int] = 25,
    max_cycles: int = 8,
    max_duration_sec: float = 300.0,
    target_level: int = 100,
    connect_timeout_sec: float = 10.0,
    login_timeout_sec: float = 30.0,
    close_when_done: bool = True,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """End-to-end Phase 1 workflow: optimize/create dedicated research character if needed, verify it live,
    then run HLIST acquisition, world inspection, and adaptive progression cycles."""
    from dod_bot_pkg.character_creation import ResearchCharacterCreator
    from dod_bot_pkg.config import load_research_character_session
    from dod_bot_pkg.research_progression import ResearchProgressionController

    if brain.is_mudlet_gameplay_locked():
        raise ResearchTransportDisabledError(
            "Direct Telnet research is disabled because Mudlet-only gameplay mode is active."
        )
    if getattr(brain, "_simulation_isolated", False):
        raise RuntimeError("Direct Telnet research cannot run under simulation isolation.")

    mud_cfg = resolve_mud_connection_config(brain.config, env=env)
    host = str(mud_cfg.get("mud_host") or "").strip()
    port = int(mud_cfg.get("mud_port") or 0)
    tcp = (
        await probe_tcp_endpoint(host, port, timeout_sec=connect_timeout_sec)
        if host and (1 <= port <= 65535)
        else {"reachable": False, "error": "invalid_mud_endpoint"}
    )
    if not tcp.get("reachable"):
        return {
            "started": False,
            "created": False,
            "authenticated": False,
            "reason": str(tcp.get("error") or "network_unreachable"),
            "tcp_probe": tcp,
        }

    creator = ResearchCharacterCreator(
        brain,
        host=host,
        port=port,
        env=env,
        max_rerolls=max_rerolls,
        connect_timeout_sec=connect_timeout_sec,
    )

    creation_res = await creator.ensure_research_character(
        preferred_name=preferred_name,
        sex=sex,
        force_new=force_new,
        close_after_verify=False,
    )
    active_client = creation_res.pop("active_client", None)
    handed_capture_id = creation_res.pop("capture_id", None)

    # Explicitly bind the dedicated research character session (preserving active_character in profiles)
    res_sess = load_research_character_session(
        brain.config.profiles_path,
        brain.config.credentials_path,
        env_path=brain.config.env_file,
        env=env,
    )
    if res_sess is not None:
        brain.use_character_session(res_sess)

    if creation_res.get("recovery_required"):
        if active_client is not None:
            try:
                await active_client.close(reason="recovery_required", notify_disconnect=False)
            except Exception:
                pass
        readiness = check_dev_research_readiness(brain, env=env)
        return {
            "started": False,
            "created": False,
            "reused": False,
            "recovery_required": True,
            "creation": creation_res,
            "authenticated": False,
            "reason": str(creation_res.get("reason") or readiness.get("reason") or "missing_credentials"),
            "readiness": readiness,
            "tcp_probe": tcp,
        }

    readiness = check_dev_research_readiness(brain, env=env)
    if not readiness["ready"]:
        if active_client is not None:
            try:
                await active_client.close(reason="not_ready", notify_disconnect=False)
            except Exception:
                pass
        return {
            "started": False,
            "created": bool(creation_res.get("created")),
            "reused": bool(creation_res.get("reused")),
            "creation": creation_res,
            "authenticated": False,
            "reason": readiness["reason"],
            "readiness": readiness,
            "tcp_probe": tcp,
        }

    session = DevTelnetResearchSession(
        brain,
        host=readiness["mud_host"],
        port=readiness["mud_port"],
        env=env,
        connect_timeout_sec=connect_timeout_sec,
        login_timeout_sec=login_timeout_sec,
    )
    if active_client is not None and active_client.is_connected() and brain.login.is_logged_in:
        auth = session.adopt_authenticated_client(active_client, capture_id=handed_capture_id)
    else:
        auth = await session.connect_and_authenticate(login_timeout_sec=login_timeout_sec)

    # If a previously un-leveled level-1 character was discarded on quit by the server, recreate seamlessly
    # NEVER recreate on wrong/rejected passwords or recovery_required states.
    auth_err_low = f"{auth.get('error') or ''} {brain.login.last_error or ''}".lower()
    if (
        not auth.get("authenticated")
        and bool(creation_res.get("reused"))
        and not creation_res.get("recovery_required")
        and not getattr(brain, "_user_botstop_tripped", False)
        and "password" not in auth_err_low
        and ("no such player" in auth_err_low or "start a new player" in auth_err_low)
    ):
        logger.warning("Reused character was not persisted on server (%s) — creating fresh research character.", auth.get("error"))
        brain.kill_switch_active = False
        creation_res = await creator.ensure_research_character(
            preferred_name=preferred_name,
            sex=sex,
            force_new=True,
            close_after_verify=False,
        )
        active_client = creation_res.pop("active_client", None)
        handed_capture_id = creation_res.pop("capture_id", None)
        res_sess = load_research_character_session(
            brain.config.profiles_path,
            brain.config.credentials_path,
            env_path=brain.config.env_file,
            env=env,
        )
        if res_sess is not None:
            brain.use_character_session(res_sess)
        readiness = check_dev_research_readiness(brain, env=env)
        if active_client is not None and active_client.is_connected() and brain.login.is_logged_in:
            auth = session.adopt_authenticated_client(active_client, capture_id=handed_capture_id)
        else:
            auth = await session.connect_and_authenticate(login_timeout_sec=login_timeout_sec)

    if not auth.get("authenticated"):
        return {
            "started": True,
            "created": bool(creation_res.get("created")),
            "reused": bool(creation_res.get("reused")),
            "creation": creation_res,
            "connected": bool(auth.get("connected")),
            "authenticated": False,
            "session_id": session.session_id,
            "reason": str(auth.get("error") or "auth_failed"),
            "readiness": readiness,
            "tcp_probe": tcp,
        }

    controller = ResearchProgressionController(brain, session, target_level=target_level)
    hlist_res: Optional[dict[str, Any]] = None
    init_res: Optional[dict[str, Any]] = None
    loop_res: Optional[dict[str, Any]] = None
    try:
        init_res = await controller.initialize_character(
            crawl_hlist_if_empty=crawl_hlist,
            max_hlist_fetches=max_hlist_fetches,
        )
        if crawl_hlist:
            # Continue advancing HLIST archive even if partially populated
            hlist_res = await session.run_hlist_crawl(max_fetches=max_hlist_fetches)
            if hasattr(brain, "world_intel"):
                brain.world_intel.index_all_help_topics(incremental=True)
                brain.world_intel.ingest_structured_tables()
                brain.world_intel.reconcile_maps_with_live_rooms()
        loop_res = await controller.run_progression_loop(
            max_cycles=max_cycles,
            max_duration_sec=max_duration_sec,
            target_level=target_level,
        )
    finally:
        if close_when_done:
            await session.close(reason="first_run_research_complete", send_quit=True)

    return {
        "started": True,
        "created": bool(creation_res.get("created")),
        "reused": bool(creation_res.get("reused")),
        "creation": creation_res,
        "connected": True,
        "authenticated": True,
        "session_id": session.session_id,
        "reason": "ok",
        "readiness": readiness,
        "tcp_probe": tcp,
        "hlist_completeness": hlist_res or brain.db.get_hlist_completeness_report(include_missing_limit=10),
        "initialization": {
            "char_name": (init_res or {}).get("char_name"),
            "commands_executed": (init_res or {}).get("commands_executed", []),
            "assessment": (init_res or {}).get("assessment", {}),
        },
        "progression": loop_res,
    }


async def inspect_character_readonly(
    brain: Any,
    *,
    character_id: str,
    commands: tuple[str, ...] = ("score", "look", "where", "quests"),
    connect_timeout_sec: float = 10.0,
    login_timeout_sec: float = 30.0,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Authenticate an existing character (never creating/altering passwords) and run read-only inspection."""
    sess = load_explicit_dev_research_session(brain, character_id=character_id, env=env)
    readiness = check_dev_research_readiness(brain, env=env)
    tcp = (
        await probe_tcp_endpoint(readiness["mud_host"], readiness["mud_port"], timeout_sec=connect_timeout_sec)
        if readiness["mud_host"] and readiness["mud_port"]
        else {"reachable": False, "error": "invalid_mud_endpoint"}
    )
    if sess is None:
        return {
            "authenticated": False,
            "connected": False,
            "character_id": character_id,
            "reason": "missing_session_profile",
            "readiness": readiness,
            "tcp_probe": tcp,
        }
    if not readiness["ready"]:
        return {
            "authenticated": False,
            "connected": False,
            "character_id": character_id,
            "char_name": sess.profile.name,
            "reason": readiness["reason"],
            "readiness": readiness,
            "tcp_probe": tcp,
        }
    if not tcp.get("reachable"):
        return {
            "authenticated": False,
            "connected": False,
            "character_id": character_id,
            "char_name": sess.profile.name,
            "reason": str(tcp.get("error") or "network_unreachable"),
            "readiness": readiness,
            "tcp_probe": tcp,
        }

    t_sess = DevTelnetResearchSession(
        brain,
        host=readiness["mud_host"],
        port=readiness["mud_port"],
        env=env,
        auto_reconnect=False,
        connect_timeout_sec=connect_timeout_sec,
        login_timeout_sec=login_timeout_sec,
    )
    auth = await t_sess.connect_and_authenticate(login_timeout_sec=login_timeout_sec)
    if not auth.get("authenticated"):
        return {
            "authenticated": False,
            "connected": bool(auth.get("connected")),
            "character_id": character_id,
            "char_name": sess.profile.name,
            "session_id": t_sess.session_id,
            "reason": str(auth.get("error") or "auth_failed"),
            "readiness": readiness,
            "tcp_probe": tcp,
        }
    try:
        inspect_out = await t_sess.inspect_world(commands=commands, index_after=False)
        st = dict(brain.db.get_character_state() or {})
    finally:
        await t_sess.close(reason="readonly_inspection_complete", send_quit=True)

    return {
        "authenticated": True,
        "connected": True,
        "character_id": character_id,
        "char_name": st.get("char_name") or sess.profile.name,
        "session_id": t_sess.session_id,
        "reason": "ok",
        "tcp_probe": tcp,
        "character_state": {
            "char_name": st.get("char_name"),
            "level": st.get("level"),
            "class_name": st.get("class_name"),
            "race": st.get("race"),
            "hp_cur": st.get("hp_cur"),
            "hp_max": st.get("hp_max"),
            "resource_type": st.get("resource_type"),
            "resource_cur": st.get("resource_cur"),
            "resource_max": st.get("resource_max"),
            "mv_cur": st.get("mv_cur"),
            "mv_max": st.get("mv_max"),
            "alignment": st.get("alignment"),
            "alignment_label": st.get("alignment_label"),
            "room_vnum": st.get("room_vnum"),
            "room_title": st.get("room_title"),
            "room_area": st.get("room_area"),
            "total_copper": st.get("total_copper"),
            "last_prompt": st.get("last_prompt"),
        },
        "commands_executed": inspect_out.get("commands_executed", 0),
        "outputs": [
            {
                "command": r.get("command"),
                "outcome": r.get("outcome"),
                "provenance": r.get("provenance"),
                "plain_lines": list(r.get("plain_lines") or [])[:40],
            }
            for r in (inspect_out.get("results") or [])
        ],
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="Dawn of Demise development-only direct Telnet research runner")
    parser.add_argument("--db", default=None, help="Path to SQLite BotDatabase (default DOD_DB_PATH or dod_master.db)")
    parser.add_argument("--profiles", default="dod_profiles.json", help="Path to profiles JSON")
    parser.add_argument("--credentials", default="dod_local_credentials.json", help="Path to local credentials JSON")
    parser.add_argument("--env-file", default=None, help="Path to optional .env config file")
    parser.add_argument("--character", default=None, help="Explicit profile ID or 'research' to load for this run")
    parser.add_argument("--validate-credentials", action="store_true", help="Validate local credentials, 0o600 permissions, and gitignore exclusions without exposing secrets or creating SQLite DB")
    parser.add_argument("--inspect-readonly", action="store_true", help="Authenticate existing character and run strictly read-only inspection (score, look, where, quests)")
    parser.add_argument("--create-and-research", action="store_true", help="Create/verify dedicated research character and run initial live research")
    parser.add_argument("--preferred-name", default=None, help="Optional pure-alpha preferred candidate name for research character creation")
    parser.add_argument("--sex", default="M", choices=("M", "F"), help="Sex choice for new research character")
    parser.add_argument("--force-new", action="store_true", help="Create a new research character even if one exists")
    parser.add_argument("--show-creation", action="store_true", help="Show persisted character optimization & creation records")
    parser.add_argument("--crawl-hlist", action="store_true", help="Run/resume exhaustive HLIST help crawl")
    parser.add_argument("--max-fetches", type=int, default=None, help="Optional cap on help entries fetched in one run")
    parser.add_argument("--run-progression", action="store_true", help="Run autonomous Phase 1 research progression loop")
    parser.add_argument("--max-cycles", type=int, default=25, help="Max progression cycles to execute")
    parser.add_argument("--max-duration", type=float, default=300.0, help="Max wall-clock seconds for progression loop")
    parser.add_argument("--target-level", type=int, default=100, help="Target progression level (default 100)")
    parser.add_argument("--progress-report", action="store_true", help="Print persisted research progression report")
    parser.add_argument("--char", default=None, help="Character name filter for --progress-report")
    parser.add_argument("--compare-characters", action="store_true", help="Compare persisted research characters by class/race")
    parser.add_argument("--recover-credentials", action="store_true", help="Securely persist user-supplied password for an existing profile in gitignored dod_local_credentials.json")
    parser.add_argument("--password-stdin", action="store_true", help="Read password from stdin (one line) when using --recover-credentials")
    parser.add_argument("--activate-mudlet-gameplay", action="store_true", help="Transition permanently to Mudlet-only autonomous gameplay mode")
    args = parser.parse_args()

    from dod_bot_pkg.config import recover_character_credentials

    resolved_env_file = args.env_file or str(Path(args.profiles).parent / ".env")
    resolved_db_path = str(
        resolve_db_path(
            BotConfig(env_file=resolved_env_file, profiles_path=args.profiles, credentials_path=args.credentials),
            explicit_db_path=args.db,
        )
    )

    if args.validate_credentials:
        readiness = check_dev_research_readiness_nonmutating(
            db_path=resolved_db_path,
            profiles_path=args.profiles,
            credentials_path=args.credentials,
            character_id=args.character,
            env_file=resolved_env_file,
        )
        res = {
            "validation": validate_startup_credentials(
                args.profiles,
                args.credentials,
                env_path=resolved_env_file,
            ),
            "readiness": readiness,
        }
        print(json.dumps(res, indent=2))
        return 0

    if args.recover_credentials:
        import getpass
        import os
        import sys

        target_char = args.character or "research"
        sess_preview = (
            load_research_character_session(args.profiles, args.credentials)
            if target_char == "research"
            else load_active_character_session(args.profiles, args.credentials, character_id=target_char)
        )
        target_name_low = (
            str(sess_preview.profile.name).strip().lower()
            if sess_preview and sess_preview.profile
            else str(target_char).strip().lower()
        )
        env_r_name = str(os.environ.get("DOD_RESEARCH_CHAR_NAME") or "").strip().lower()
        env_c_name = str(os.environ.get("DOD_CHAR_NAME") or "").strip().lower()
        supplied_pw = ""
        if args.password_stdin:
            supplied_pw = sys.stdin.readline().rstrip("\r\n")
        elif os.environ.get("DOD_RESEARCH_CHAR_PASSWORD") and (
            not env_r_name or env_r_name == target_name_low
        ):
            supplied_pw = str(os.environ["DOD_RESEARCH_CHAR_PASSWORD"])
        elif os.environ.get("DOD_CHAR_PASSWORD") and env_c_name and env_c_name == target_name_low:
            supplied_pw = str(os.environ["DOD_CHAR_PASSWORD"])
        elif sys.stdin.isatty():
            supplied_pw = getpass.getpass(f"Enter existing MUD password for '{target_char}': ")
        else:
            raise SystemExit(
                "Non-interactive shell: supply password via --password-stdin or matching DOD_RESEARCH_CHAR_PASSWORD env var."
            )
        rec_res = recover_character_credentials(
            args.profiles,
            args.credentials,
            character_id=target_char,
            password=supplied_pw,
        )
        res = {
            **rec_res,
            "readiness_after": check_dev_research_readiness_nonmutating(
                db_path=resolved_db_path,
                profiles_path=args.profiles,
                credentials_path=args.credentials,
                character_id=target_char,
                env_file=resolved_env_file,
            ),
            "validation_after": validate_startup_credentials(
                args.profiles,
                args.credentials,
                env_path=resolved_env_file,
            ),
        }
        print(json.dumps(res, indent=2))
        return 0

    from dod_bot_pkg.brain import BotBrain
    from dod_bot_pkg.research_progression import (
        build_saved_progress_report,
        compare_saved_characters,
    )

    brain = BotBrain(
        BotConfig(
            env_file=resolved_env_file,
            db_path=resolved_db_path,
            profiles_path=args.profiles,
            credentials_path=args.credentials,
        )
    )
    try:
        if args.character:
            load_explicit_dev_research_session(brain, character_id=args.character)
        if args.inspect_readonly:
            target_char = args.character or "research"
            res = asyncio.run(
                inspect_character_readonly(
                    brain,
                    character_id=target_char,
                )
            )
        elif args.activate_mudlet_gameplay:
            res = asyncio.run(brain.activate_mudlet_gameplay_mode(reason="cli_transition"))
        elif args.show_creation:
            res = {
                "latest_completed": brain.db.get_latest_completed_creation(),
                "creations": brain.db.list_character_creations(limit=20),
            }
        elif args.compare_characters:
            res = compare_saved_characters(brain.db)
        elif args.progress_report:
            res = build_saved_progress_report(brain.db, args.char)
        elif args.create_and_research:
            res = asyncio.run(
                ensure_research_character_and_run(
                    brain,
                    preferred_name=args.preferred_name,
                    sex=args.sex,
                    force_new=args.force_new,
                    crawl_hlist=args.crawl_hlist,
                    max_hlist_fetches=args.max_fetches if args.max_fetches is not None else 25,
                    max_cycles=args.max_cycles,
                    max_duration_sec=args.max_duration,
                    target_level=args.target_level,
                )
            )
        elif args.run_progression:
            res = asyncio.run(
                auto_start_research_progression(
                    brain,
                    max_cycles=args.max_cycles,
                    max_duration_sec=args.max_duration,
                    target_level=args.target_level,
                    crawl_hlist_if_empty=args.crawl_hlist,
                    max_hlist_fetches=args.max_fetches,
                )
            )
        else:
            res = asyncio.run(
                auto_start_dev_research(
                    brain,
                    crawl_hlist=args.crawl_hlist,
                    max_hlist_fetches=args.max_fetches,
                )
            )
        print(json.dumps(res, indent=2))
        return 0
    finally:
        brain.db.conn.close()


if __name__ == "__main__":
    raise SystemExit(_main())

