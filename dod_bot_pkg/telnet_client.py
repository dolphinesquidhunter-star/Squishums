"""Independent Python asyncio Telnet testing tool for Dawn of Demise (Python 3.10+ stdlib only).

ARCHITECTURE BOUNDARY:
- TelnetLineClient is permitted ONLY as an independent testing/diagnostic tool.
- Operational gameplay observations and commands MUST use Mudlet -> Bridge -> BotBrain
  -> BotOrchestrator -> CommandGate -> Bridge -> Mudlet -> Game.

Features:
- RFC 854/857/858 Telnet IAC negotiation & subnegotiation (SB..SE) stripping.
- Handles SMAUG/DoD `\n\r`, `\r\n`, `\n`, and NUL-padded line streams cleanly.
- Detects `IAC GA` / `IAC EOR` and non-newline prompt tails (`Enter your character's
  name or type NEW: `, `Password: `, game prompts, pager prompts) via short tail flush.
- Never echoes or logs commands marked sensitive; strips embedded CR/LF from outbound commands.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Callable, Optional

from dod_bot_pkg.parser import is_pager_prompt, looks_like_prompt, strip_ansi

logger = logging.getLogger("dod_telnet")

# Telnet protocol bytes (RFC 854)
IAC = 255
DONT = 254
DO = 253
WONT = 252
WILL = 251
SB = 250
GA = 249
NOP = 241
SE = 240
EOR = 239

OPT_ECHO = 1
OPT_SGA = 3

_INTERACTIVE_PROMPT_TAIL_RE = re.compile(
    r"(?:Enter your character'?s name or type NEW\s*:?\s*$|"
    r"^Password\s*:?\s*$|"
    r"Press\s*\[?ENTER\]?\s*$|"
    r"\([Yy]/[Nn]\)\s*:?\s*$|"
    r"^\s*>\s*$)",
    re.IGNORECASE,
)

LineCallback = Callable[[str, str, bool], None]
RawBytesCallback = Callable[[bytes], None]
DisconnectCallback = Callable[[str], None]


def is_interactive_prompt_tail(plain: str) -> bool:
    """Return True if a partial non-newline line looks like a complete interactive prompt."""
    clean = strip_ansi(plain).strip()
    if not clean:
        return False
    if looks_like_prompt(clean) or is_pager_prompt(clean):
        return True
    if _INTERACTIVE_PROMPT_TAIL_RE.search(clean):
        return True
    return False


class TelnetLineClient:
    """Asyncio Telnet transport emitting clean decoded lines and partial prompt tails."""

    def __init__(
        self,
        host: str = "tdod.org",
        port: int = 4000,
        *,
        on_line: Optional[LineCallback] = None,
        on_raw_bytes: Optional[RawBytesCallback] = None,
        on_disconnect: Optional[DisconnectCallback] = None,
        prompt_flush_delay_sec: float = 0.12,
        fallback_flush_delay_sec: float = 0.35,
        connect_timeout_sec: float = 10.0,
    ) -> None:
        self.host = str(host)
        self.port = int(port)
        self._on_line = on_line
        self._on_raw_bytes = on_raw_bytes
        self._on_disconnect = on_disconnect
        self.prompt_flush_delay_sec = max(0.02, float(prompt_flush_delay_sec))
        self.fallback_flush_delay_sec = max(
            self.prompt_flush_delay_sec, float(fallback_flush_delay_sec)
        )
        self.connect_timeout_sec = max(0.5, float(connect_timeout_sec))

        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._read_task: Optional[asyncio.Task[None]] = None
        self._flush_task: Optional[asyncio.Task[None]] = None
        self._line_buf = bytearray()
        self._neg_state = "DATA"
        self._neg_cmd = 0
        self._sent_neg: dict[int, int] = {}
        self._connected = False
        self._closing = False
        self._disconnect_notified = False
        self.bytes_received = 0
        self.lines_received = 0
        self.last_disconnect_reason: Optional[str] = None

    def is_connected(self) -> bool:
        return bool(
            self._connected
            and not self._closing
            and self._writer is not None
            and not self._writer.is_closing()
        )

    async def connect(self) -> None:
        if self.is_connected():
            return
        self._closing = False
        self._disconnect_notified = False
        self.last_disconnect_reason = None
        self._line_buf.clear()
        self._neg_state = "DATA"
        self._neg_cmd = 0
        self._sent_neg.clear()
        self.bytes_received = 0
        self.lines_received = 0

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, limit=1024 * 1024),
            timeout=self.connect_timeout_sec,
        )
        self._reader = reader
        self._writer = writer
        self._connected = True
        self._read_task = asyncio.create_task(self._read_loop())
        logger.info("Connected direct Telnet session to %s:%d", self.host, self.port)

    async def send_command(self, command: str) -> None:
        if not self.is_connected() or self._writer is None:
            raise ConnectionError("Telnet transport is not connected")
        safe_line = str(command or "").replace("\r", "").replace("\n", "")
        self._writer.write((safe_line + "\r\n").encode("utf-8", errors="replace"))
        await self._writer.drain()

    async def close(self, reason: str = "closed", *, notify_disconnect: bool = False) -> None:
        self._closing = True
        self._connected = False
        self.last_disconnect_reason = reason
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
        self._flush_task = None

        current = asyncio.current_task()
        if (
            self._read_task is not None
            and not self._read_task.done()
            and self._read_task is not current
        ):
            self._read_task.cancel()
            try:
                await self._read_task
            except asyncio.CancelledError:
                pass
        self._read_task = None

        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
            self._writer = None
        self._reader = None

        if notify_disconnect and not self._disconnect_notified:
            self._disconnect_notified = True
            if self._on_disconnect is not None:
                self._on_disconnect(reason)

    def _send_iac_reply(self, cmd: int, opt: int) -> None:
        if self._writer is None or self._writer.is_closing():
            return
        if self._sent_neg.get(opt) == cmd:
            return
        self._sent_neg[opt] = cmd
        try:
            self._writer.write(bytes((IAC, cmd, opt)))
        except Exception:
            pass

    def _emit_buffer(self, *, is_prompt_hint: bool = False) -> None:
        raw_bytes = bytes(self._line_buf)
        self._line_buf.clear()
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        plain = strip_ansi(raw_text)
        hint = bool(is_prompt_hint and looks_like_prompt(plain))
        self.lines_received += 1
        if self._on_line is not None:
            self._on_line(raw_text, plain, hint)

    def _cancel_flush_timer(self) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
        self._flush_task = None

    def _schedule_flush_timer(self) -> None:
        self._cancel_flush_timer()
        if not self._line_buf:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._flush_task = loop.create_task(self._flush_tail_after_idle())

    async def _flush_tail_after_idle(self) -> None:
        try:
            await asyncio.sleep(self.prompt_flush_delay_sec)
            if not self._line_buf or not self.is_connected():
                return
            plain = strip_ansi(bytes(self._line_buf).decode("utf-8", errors="replace"))
            if is_interactive_prompt_tail(plain) and not re.search(rb"\x1b(?:\[[0-9;?]*)?$", bytes(self._line_buf)):
                self._emit_buffer(is_prompt_hint=looks_like_prompt(plain))
                return
            rem = max(0.01, self.fallback_flush_delay_sec - self.prompt_flush_delay_sec)
            await asyncio.sleep(rem)
            if self._line_buf and self.is_connected():
                # Do not slice mid-ANSI CSI escape sequence across TCP packet boundaries
                if re.search(rb"\x1b(?:\[[0-9;?]*)?$", bytes(self._line_buf)):
                    await asyncio.sleep(min(0.8, self.fallback_flush_delay_sec))
                if self._line_buf and self.is_connected():
                    plain2 = strip_ansi(bytes(self._line_buf).decode("utf-8", errors="replace"))
                    self._emit_buffer(is_prompt_hint=looks_like_prompt(plain2))
        except asyncio.CancelledError:
            pass

    def _feed_bytes(self, data: bytes) -> None:
        self.bytes_received += len(data)
        if data and self._on_raw_bytes is not None:
            self._on_raw_bytes(bytes(data))
        self._cancel_flush_timer()

        for b in data:
            if self._neg_state == "DATA":
                if b == IAC:
                    self._neg_state = "IAC"
                elif b in (0, 13):  # strip NUL and CR (\n\r and \r\n normalize cleanly to \n)
                    continue
                elif b == 10:  # LF
                    self._emit_buffer(is_prompt_hint=False)
                else:
                    self._line_buf.append(b)
            elif self._neg_state == "IAC":
                if b == IAC:
                    self._line_buf.append(IAC)
                    self._neg_state = "DATA"
                elif b in (WILL, WONT, DO, DONT):
                    self._neg_cmd = b
                    self._neg_state = "NEGOTIATE"
                elif b == SB:
                    self._neg_state = "SB"
                elif b in (GA, EOR):
                    if self._line_buf:
                        plain = strip_ansi(bytes(self._line_buf).decode("utf-8", errors="replace"))
                        self._emit_buffer(is_prompt_hint=looks_like_prompt(plain))
                    self._neg_state = "DATA"
                else:
                    self._neg_state = "DATA"
            elif self._neg_state == "NEGOTIATE":
                opt = b
                if self._neg_cmd == WILL:
                    reply = DO if opt in (OPT_ECHO, OPT_SGA) else DONT
                    self._send_iac_reply(reply, opt)
                elif self._neg_cmd == WONT:
                    self._send_iac_reply(DONT, opt)
                elif self._neg_cmd == DO:
                    self._send_iac_reply(WONT, opt)
                elif self._neg_cmd == DONT:
                    self._send_iac_reply(WONT, opt)
                self._neg_state = "DATA"
            elif self._neg_state == "SB":
                if b == IAC:
                    self._neg_state = "SB_IAC"
            elif self._neg_state == "SB_IAC":
                if b == SE:
                    self._neg_state = "DATA"
                elif b == IAC:
                    self._neg_state = "SB_IAC"
                else:
                    self._neg_state = "SB"

        if self._line_buf:
            self._schedule_flush_timer()

    async def _read_loop(self) -> None:
        reason = "eof"
        try:
            assert self._reader is not None
            while not self._closing:
                chunk = await self._reader.read(4096)
                if not chunk:
                    reason = "remote_closed"
                    break
                self._feed_bytes(chunk)
        except asyncio.CancelledError:
            reason = self.last_disconnect_reason or "cancelled"
            raise
        except Exception as exc:
            reason = f"read_error:{type(exc).__name__}"
        finally:
            self._cancel_flush_timer()
            if self._line_buf:
                plain = strip_ansi(bytes(self._line_buf).decode("utf-8", errors="replace"))
                self._emit_buffer(is_prompt_hint=looks_like_prompt(plain))
            self._connected = False
            self.last_disconnect_reason = reason
            if self._writer is not None and not self._writer.is_closing():
                try:
                    self._writer.close()
                except Exception:
                    pass
            if not self._closing and not self._disconnect_notified:
                self._disconnect_notified = True
                if self._on_disconnect is not None:
                    self._on_disconnect(reason)
