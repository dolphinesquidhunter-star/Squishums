"""Autonomous, resumable database crawlers for Dawn of Demise.

Runs automatically on first start (when enabled via #botstart) and fills
dod_master.db idempotently:
1. `help class` (13 classes, 0-12) -> `slist <class>` (queues refused classes
   for automatic retry when a matching class logs in).
2. `hlist 0 <max level>` -> `help <first keyword>` for each missing entry
   (tracks max level covered; re-runs if a higher-level character logs in).
3. Race & class help pages (`help <race>`, `help <class>`).
4. `areas`, `deities`, `quests`, `clans`, `socials` (headers only).
5. Produces a summary report of counts per table.

Every command capture uses a prompt-delimited CaptureSession, waits 0.8-2.5s
non-combat jitter between commands, logs anything unrecognized to
`unknown_lines`, and stops immediately if `#botstop` is triggered.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from config import KNOWN_CLASSES, KNOWN_RACES
from db import BotDatabase
from parser import (
    parse_help_class_block,
    parse_hlist_block,
    parse_slist_block,
    parse_socials_headers,
    strip_ansi,
)

logger = logging.getLogger("dod_crawler")

SendCommandFn = Callable[[str], Awaitable[None]]
IsStoppedFn = Callable[[], bool]


@dataclass
class CaptureSession:
    command: str
    raw_lines: list[str] = field(default_factory=list)
    plain_lines: list[str] = field(default_factory=list)
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def append(self, raw_ansi: str, plain: str) -> None:
        self.raw_lines.append(raw_ansi)
        self.plain_lines.append(plain)

    def complete(self) -> None:
        self.done.set()


def _format_help_cmd(keyword: str) -> str:
    kw = keyword.strip()
    if " " in kw and not (kw.startswith("'") and kw.endswith("'")):
        return f"help '{kw}'"
    return f"help {kw}"


class MasterCrawler:
    def __init__(
        self,
        db: BotDatabase,
        send_cmd: SendCommandFn,
        is_stopped: IsStoppedFn,
        max_hlist_level: int = 100,
    ) -> None:
        self.db = db
        self.send_cmd = send_cmd
        self.is_stopped = is_stopped
        self.max_hlist_level = max_hlist_level
        self.active_capture: Optional[CaptureSession] = None
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def on_line(self, raw_ansi: str, plain: str, is_prompt: bool) -> bool:
        """Feed incoming lines into active capture. Returns True if consumed."""
        if self.active_capture is None:
            return False
        if is_prompt:
            self.active_capture.complete()
            return False
        self.active_capture.append(raw_ansi, plain)
        return True

    def abort_capture(self) -> None:
        if self.active_capture is not None:
            self.active_capture.complete()
            self.active_capture = None

    async def run_command_and_capture(
        self, command: str, timeout: float = 30.0
    ) -> Optional[CaptureSession]:
        if self.is_stopped():
            return None
        session = CaptureSession(command=command)
        self.active_capture = session
        await self.send_cmd(command)
        try:
            await asyncio.wait_for(session.done.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Capture timed out after %.1fs for: %s", timeout, command)
        finally:
            if self.active_capture is session:
                self.active_capture = None
        if self.is_stopped():
            return None
        return session

    async def run_full_crawl(self) -> dict[str, int]:
        if self._running:
            return self.db.get_table_counts_report()
        self._running = True
        try:
            state = self.db.get_character_state()
            char_level = state.get("level") or self.max_hlist_level
            char_class = state.get("class_name")

            # Seed known 13 classes & 18 races idempotently so nothing is skipped
            for idx, cls_name in enumerate(KNOWN_CLASSES):
                self.db.ensure_class_crawl_entry(cls_name, idx)

            # 1. `help class` (discover/confirm 0-12 classes)
            if not self.is_stopped() and not self.db.has_command_capture("help class"):
                await self._crawl_help_class()

            # 2. `slist <class>` for all pending classes (or refused classes matching current class)
            if not self.is_stopped():
                await self._crawl_slists(char_class)

            # 3. `hlist 0 <max_level>` if never run or current character can see higher levels
            hlist_cov = self.db.get_crawl_coverage("hlist")
            if not self.is_stopped() and (
                hlist_cov.get("status") != "done"
                or int(hlist_cov.get("max_level_covered", -1)) < int(char_level)
            ):
                await self._crawl_hlist(char_level)

            # 4. `help <first keyword>` for every help_topics row missing body_plain
            if not self.is_stopped():
                await self._crawl_missing_help_bodies()

            # 5. Race & class help pages (18 races + 13 classes)
            if not self.is_stopped():
                await self._crawl_race_and_class_helps()

            # 6. `areas`, `deities`, `quests`, `clans`, `socials` headers only
            if not self.is_stopped():
                await self._crawl_world_indexes()

            report = self.db.get_table_counts_report()
            self.db.set_kv("last_crawl_report", report)
            self._log_summary_report(report)
            return report
        finally:
            self._running = False
            self.abort_capture()

    async def _crawl_help_class(self) -> None:
        cap = await self.run_command_and_capture("help class", timeout=20.0)
        if not cap or not cap.plain_lines:
            return
        raw_block = "\n".join(cap.raw_lines)
        plain_block = "\n".join(cap.plain_lines)
        self.db.save_command_capture("help class", raw_block, plain_block)
        parsed = parse_help_class_block(cap.plain_lines)
        if not parsed:
            for line_r, line_p in zip(cap.raw_lines, cap.plain_lines):
                if line_p.strip():
                    self.db.log_unknown_line(line_r, line_p.strip(), "crawl_help_class")
        for idx, cls_name in parsed:
            self.db.ensure_class_crawl_entry(cls_name, idx)

    async def _crawl_slists(self, char_class: Optional[str]) -> None:
        pending = self.db.get_classes_to_crawl(char_class)
        for row in pending:
            if self.is_stopped():
                return
            cls_name = row["class_name"]
            cap = await self.run_command_and_capture(f"slist {cls_name}", timeout=30.0)
            if not cap:
                return
            entries, unknown = parse_slist_block(cls_name, cap.plain_lines)
            if entries:
                for e in entries:
                    self.db.upsert_skill(
                        class_name=e["class"],
                        entry_type=e["type"],
                        level=e["level"],
                        name=e["name"],
                        adept_pct=e["adept_pct"],
                    )
                self.db.set_class_crawl_status(
                    cls_name, "done", last_character_class=char_class
                )
                for u in unknown:
                    self.db.log_unknown_line(u, u, f"crawl_slist_{cls_name}")
            else:
                refusal_text = "\n".join(cap.plain_lines).strip()
                self.db.set_class_crawl_status(
                    cls_name,
                    "refused_wrong_class",
                    refusal_message=refusal_text,
                    last_character_class=char_class,
                )
                for line_r, line_p in zip(cap.raw_lines, cap.plain_lines):
                    if line_p.strip():
                        self.db.log_unknown_line(line_r, line_p.strip(), f"crawl_slist_refused_{cls_name}")

    async def _crawl_hlist(self, char_level: int) -> None:
        self.db.set_crawl_coverage("hlist", "in_progress", max_level_covered=char_level)
        cap = await self.run_command_and_capture(
            f"hlist 0 {self.max_hlist_level}", timeout=60.0
        )
        if not cap:
            return
        lvl_range, entries, unknown = parse_hlist_block(cap.plain_lines)
        for u in unknown:
            self.db.log_unknown_line(u, u, "crawl_hlist")
        for e in entries:
            self.db.upsert_help_topic(
                primary_keyword=e["primary_keyword"],
                min_level=e["min_level"],
                aliases=e["aliases"],
                keywords_raw=e["keywords_raw"],
                hlist_level_seen=char_level,
            )
        covered_max = lvl_range[1] if lvl_range else char_level
        self.db.set_crawl_coverage(
            "hlist",
            "done",
            max_level_covered=covered_max,
            notes=f"Captured {len(entries)} topics",
        )

    async def _crawl_missing_help_bodies(self) -> None:
        missing = self.db.get_help_topics_missing_body()
        logger.info("Help crawl resuming: %d topics missing body text.", len(missing))
        for item in missing:
            if self.is_stopped():
                return
            kw = item["primary_keyword"]
            cmd = _format_help_cmd(kw)
            cap = await self.run_command_and_capture(cmd, timeout=20.0)
            if not cap:
                return
            raw_block = "\n".join(cap.raw_lines)
            plain_block = "\n".join(cap.plain_lines)
            self.db.upsert_help_topic(
                primary_keyword=kw,
                min_level=item["min_level"],
                aliases=json_loads_safe(item["aliases_json"], [kw]),
                keywords_raw=kw,
                body_raw_ansi=raw_block,
                body_plain=plain_block,
            )

    async def _crawl_race_and_class_helps(self) -> None:
        targets = list(KNOWN_RACES) + list(KNOWN_CLASSES)
        for name in targets:
            if self.is_stopped():
                return
            cmd = _format_help_cmd(name)
            if self.db.has_command_capture(cmd) and self.db.has_help_topic_body(name.upper()):
                continue
            cap = await self.run_command_and_capture(cmd, timeout=20.0)
            if not cap:
                return
            raw_block = "\n".join(cap.raw_lines)
            plain_block = "\n".join(cap.plain_lines)
            self.db.save_command_capture(cmd, raw_block, plain_block)
            self.db.upsert_help_topic(
                primary_keyword=name.upper(),
                min_level=0,
                aliases=[name.upper()],
                keywords_raw=name.upper(),
                body_raw_ansi=raw_block,
                body_plain=plain_block,
            )

    async def _crawl_world_indexes(self) -> None:
        for cmd in ("areas", "deities", "quests", "clans", "socials"):
            if self.is_stopped():
                return
            if self.db.has_command_capture(cmd):
                continue
            cap = await self.run_command_and_capture(cmd, timeout=30.0)
            if not cap:
                return
            raw_block = "\n".join(cap.raw_lines)
            plain_block = "\n".join(cap.plain_lines)
            self.db.save_command_capture(cmd, raw_block, plain_block)

            if cmd == "socials":
                socials, unknown = parse_socials_headers(cap.plain_lines)
                for s in socials:
                    self.db.upsert_social_header(s)
                for u in unknown:
                    self.db.log_unknown_line(u, u, "crawl_socials")
            else:
                self._ingest_generic_index_lines(cmd, cap.raw_lines, cap.plain_lines)

    def _ingest_generic_index_lines(
        self, cmd: str, raw_lines: list[str], plain_lines: list[str]
    ) -> None:
        """Store lines from areas/deities/quests/clans without inventing unverified column formats.

        Lines that do not match an unambiguous row pattern are logged to `unknown_lines`
        for format verification while the full command capture is preserved.
        """
        for raw, plain in zip(raw_lines, plain_lines):
            s = strip_ansi(plain).strip()
            if not s or set(s) <= set("-=_* "):
                continue
            if cmd == "areas":
                # Conservative match for SMAUG area rows, e.g. "{ 1 10} Author   Area Name"
                m = re.match(r"^[\[{]\s*([^\]}]+)\s*[\]}]\s+(\S+)\s+(.+)$", s)
                if m:
                    self.db.upsert_area(
                        name=m.group(3).strip(),
                        raw_line=s,
                        level_range=m.group(1).strip(),
                        author=m.group(2).strip(),
                    )
                else:
                    self.db.log_unknown_line(raw, s, "crawl_areas")
            else:
                # deities / quests / clans: store non-header candidate names and log raw line
                # to unknown_lines if it looks like prose/column header so nothing is misparsed.
                if len(s.split()) <= 4 and not s.endswith(":"):
                    self.db.upsert_simple_entity(cmd, s, s)
                else:
                    self.db.log_unknown_line(raw, s, f"crawl_{cmd}")

    @staticmethod
    def _log_summary_report(report: dict[str, int]) -> None:
        logger.info("=== Dawn of Demise Crawl Summary Report ===")
        for table, count in report.items():
            logger.info("  %-24s : %d", table, count)


def json_loads_safe(raw: str, fallback: list[str]) -> list[str]:
    import json

    try:
        val = json.loads(raw)
        if isinstance(val, list):
            return [str(x) for x in val]
    except Exception:
        pass
    return fallback
