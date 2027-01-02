"""Autonomous, resumable database crawlers for Dawn of Demise (Python 3.10+ stdlib only).

All commands are routed strictly through CommandGate (Global Rule 1).
Resumable across restarts via SQLite checkpoints in `dod_master.db`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from typing import Any, Callable, Optional

from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import KNOWN_CLASSES, KNOWN_RACES
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.parser import (
    parse_commands_output,
    parse_help_class_block,
    parse_hlist_block,
    parse_slist_block,
    parse_socials_headers,
    strip_ansi,
)
from dod_bot_pkg.knowledge import KnowledgeManager
from dod_bot_pkg.quest_catalog import QuestCatalogManager
from dod_bot_pkg.world_intelligence import WorldIntelligenceEngine

logger = logging.getLogger("dod_crawler")

IsStoppedFn = Callable[[], bool]


def _format_help_cmd(keyword: str) -> str:
    kw = keyword.strip()
    if " " in kw and not (kw.startswith("'") and kw.endswith("'")):
        return f"help '{kw}'"
    return f"help {kw}"


def _json_loads_safe(raw: str, fallback: list[str]) -> list[str]:
    try:
        val = json.loads(raw)
        if isinstance(val, list):
            return [str(x) for x in val]
    except Exception:
        pass
    return fallback


_HELP_REFUSAL_SUBSTRINGS: tuple[str, ...] = (
    "no help on",
    "no help found",
    "no such help",
    "sorry, no help",
    "immortal only",
    "for immortals only",
    "that is an immortal",
    "you cannot",
    "you can't",
    "you aren't high enough level",
    "you are not high enough level",
    "permission denied",
    "huh?",
)


_IMMORTAL_HELP_SUBSTRINGS: tuple[str, ...] = (
    "immortal only",
    "for immortals only",
    "that is an immortal",
    "only immortals may",
)
_PAGER_LINE_RE = re.compile(
    r"^\s*(?:\[?\s*(?:hit|press)\s+(?:return|enter)\s+to\s+continue[^\]]*\]?|--\s*more\s*--|\(continue\)|\(c\)ontinue.*)\s*$",
    re.IGNORECASE,
)
_HLIST_TOTAL_RE = re.compile(
    r"^\s*(?:total\s*[:=]?\s*)?(\d+)\s+(?:pages?|help\s+topics?|entries?|topics?)\s+(?:found|listed|total)?\.?\s*$",
    re.IGNORECASE,
)


def _classify_help_response(plain_block: str) -> str:
    """Classify a raw help command response as empty, immortal_only, refused, or captured."""
    low = strip_ansi(plain_block or "").strip().lower()
    if not low:
        return "empty"
    if len(low) <= 240:
        if any(tok in low for tok in _IMMORTAL_HELP_SUBSTRINGS):
            return "immortal_only"
        if any(tok in low for tok in _HELP_REFUSAL_SUBSTRINGS):
            return "refused"
    return "captured"


def _is_help_refusal_or_missing(plain_block: str) -> bool:
    return _classify_help_response(plain_block) != "captured"


def _extract_hlist_declared_total(plain_lines: list[str]) -> int:
    declared = 0
    for ln in plain_lines:
        m = _HLIST_TOTAL_RE.match(strip_ansi(ln).strip())
        if m:
            declared = max(declared, int(m.group(1)))
    return declared


def _has_hlist_footer(plain_lines: list[str]) -> bool:
    for ln in plain_lines:
        if _HLIST_TOTAL_RE.match(strip_ansi(ln).strip()):
            return True
    return False


def _strip_pager_lines(lines: list[str]) -> list[str]:
    return [ln for ln in lines if not _PAGER_LINE_RE.match(strip_ansi(ln).strip())]


ESSENTIAL_HELP_TOPICS: tuple[str, ...] = (
    "areas",
    "quests",
    "deities",
    "recall",
    "death",
    "alignment",
    "practice",
    "wimpy",
    "flee",
    "start",
    "read",
    "recite",
    "drop",
    "where",
    "affects",
    "pcolors",
    "immprompt",
)

ESSENTIAL_INDEX_COMMANDS: tuple[str, ...] = ("areas", "deities", "quests")
REMAINING_INDEX_COMMANDS: tuple[str, ...] = ("clans", "socials")


class MasterCrawler:
    """Fills help_topics, skills, areas, deities, quests, clans, socials_headers idempotently."""

    def __init__(
        self,
        db: BotDatabase,
        gate: CommandGate,
        is_stopped: Optional[IsStoppedFn] = None,
        max_hlist_level: int = 100,
        quest_report_path: Optional[str] = None,
        is_captures_failing: Optional[Callable[[], bool]] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[WorldIntelligenceEngine] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        max_help_attempts: int = 4,
        retry_backoff_base_sec: float = 5.0,
    ) -> None:
        self.db = db
        self.gate = gate
        self._external_is_stopped = is_stopped or (lambda: False)
        self._is_captures_failing = is_captures_failing or (lambda: False)
        self.max_hlist_level = max_hlist_level
        self.quest_report_path = quest_report_path
        self.quest_catalog = QuestCatalogManager(
            db, report_path=quest_report_path or "docs/quest_report.txt"
        )
        self._wall_clock = wall_clock or getattr(db, "_wall_clock", None) or time.time
        self.knowledge = knowledge if knowledge is not None else KnowledgeManager(db, clock=self._wall_clock)
        self.world_intel = world_intel or WorldIntelligenceEngine(db, wall_clock=self._wall_clock)
        self.max_help_attempts = max(1, int(max_help_attempts))
        self.retry_backoff_base_sec = max(0.0, float(retry_backoff_base_sec))
        self._active_hlist_run_id: Optional[str] = None
        self._running = False
        self.paused = False
        self.pause_reason: Optional[str] = None

    def is_stopped(self) -> bool:
        return bool(self._external_is_stopped() or self.paused or self._is_captures_failing())

    def pause(self, reason: str = "capture_timeout") -> None:
        self.paused = True
        self.pause_reason = reason

    def resume(self) -> None:
        self.paused = False
        self.pause_reason = None

    @property
    def is_running(self) -> bool:
        return self._running

    async def _send_gate(self, command: str, cooldown_key: str) -> Optional[list[str]]:
        if self.is_stopped():
            return None
        try:
            res = await self.gate.send(command, cooldown_key=cooldown_key)
        except FailedActionError as exc:
            logger.warning("CommandGate blocked crawler cmd '%s': %s", command, exc)
            return None
        if self._is_captures_failing():
            return None
        return res.lines

    async def _fetch_and_store_help_topic(
        self,
        keyword: str,
        *,
        min_level: int = 0,
        aliases: Optional[list[str]] = None,
        keywords_raw: Optional[str] = None,
        char_name: Optional[str] = None,
        force_retry: bool = False,
        force_refresh: bool = False,
        index_immediately: bool = True,
    ) -> str:
        """Fetch one help entry through CommandGate with immutable verbatim archival,
        non-destructive overwrite protection, retry scheduling, and structured indexing.
        Returns one of: 'skipped', 'captured', 'immortal_only', 'refused',
        'retry_scheduled', 'failed', 'interrupted'."""
        raw_kw = keyword.strip()
        kw = raw_kw.upper()
        if not kw:
            return "skipped"
        cmd = _format_help_cmd(raw_kw)
        existing_row = self.db.conn.execute(
            "SELECT body_raw_ansi, body_plain FROM help_topics WHERE primary_keyword = ?",
            (kw,),
        ).fetchone()
        existing_plain = existing_row["body_plain"] if existing_row else None
        if existing_plain is not None and _classify_help_response(existing_plain) == "captured" and not force_refresh:
            raw_existing = (
                existing_row["body_raw_ansi"]
                if existing_row and existing_row["body_raw_ansi"] is not None
                else existing_plain
            )
            sha = self.world_intel.archive_verbatim_help_entry(
                kw, raw_existing, existing_plain, captured_by_char=char_name, source_command=cmd
            )
            self.db.update_hlist_manifest_status(kw, "captured", body_sha256=sha)
            self.db.mark_command_help_verified(kw, verified=True, help_keyword=kw)
            return "skipped"

        manifest_row = self.db.get_hlist_manifest_entry(kw)
        if manifest_row:
            m_status = str(manifest_row.get("status") or "")
            if m_status in {"captured", "immortal_only", "refused", "failed"} and not force_retry and not force_refresh:
                return "skipped"
            if m_status == "retry_scheduled" and not force_retry and not force_refresh:
                next_retry_at = manifest_row.get("next_retry_at")
                if next_retry_at is not None and float(next_retry_at) > float(self._wall_clock()):
                    return "skipped"
                # Respect active CommandGate cooldown without churning
                if self.gate.is_on_cooldown(f"crawl:help:{kw.lower()}"):
                    return "skipped"

        if self.is_stopped():
            return "interrupted"

        lines = await self._send_gate(cmd, f"crawl:help:{kw.lower()}")
        if lines is None:
            if self.is_stopped():
                return "interrupted"
            return self._schedule_help_retry(kw, "gate_blocked_or_timeout")

        filtered_raw = _strip_pager_lines(lines)
        raw_block = "\n".join(filtered_raw)
        plain_block = "\n".join(strip_ansi(l) for l in filtered_raw)
        outcome = _classify_help_response(plain_block)
        if outcome == "empty":
            if self.is_stopped():
                return "interrupted"
            return self._schedule_help_retry(kw, "empty_response")

        alias_list = aliases if aliases else [kw]
        kw_raw = keywords_raw or kw
        self.db.save_command_capture(cmd, raw_block, plain_block)
        sha = self.world_intel.archive_verbatim_help_entry(
            kw, raw_block, plain_block, captured_by_char=char_name, source_command=cmd
        )
        self.db.upsert_help_topic(
            primary_keyword=kw,
            min_level=min_level,
            aliases=alias_list,
            keywords_raw=kw_raw,
            body_raw_ansi=raw_block,
            body_plain=plain_block,
        )
        self.db.update_hlist_manifest_status(
            kw,
            outcome,
            body_sha256=sha,
            last_error=None if outcome == "captured" else outcome,
            increment_attempt=True,
        )
        self.db.mark_command_help_verified(kw, verified=(outcome == "captured"), help_keyword=kw)
        if outcome == "captured" and index_immediately:
            self.world_intel.extract_help_entry(kw)
        return outcome

    def _schedule_help_retry(self, primary_keyword: str, error_reason: str) -> str:
        kw = primary_keyword.strip().upper()
        row = self.db.get_hlist_manifest_entry(kw)
        if row is None:
            self.db.upsert_hlist_manifest_entry(
                kw,
                min_level=0,
                aliases=[kw],
                keywords_raw=kw,
                max_attempts=self.max_help_attempts,
            )
            row = self.db.get_hlist_manifest_entry(kw)
        prev_attempts = int(row["attempts"]) if row else 0
        max_att = int(row["max_attempts"]) if row else self.max_help_attempts
        next_attempts = prev_attempts + 1
        if next_attempts >= max_att:
            self.db.update_hlist_manifest_status(
                kw,
                "failed",
                last_error=error_reason,
                increment_attempt=True,
            )
            return "failed"
        delay = max(1.0, self.retry_backoff_base_sec * (2 ** prev_attempts))
        next_at = float(self._wall_clock()) + delay
        self.db.update_hlist_manifest_status(
            kw,
            "retry_scheduled",
            last_error=error_reason,
            next_retry_at=next_at,
            increment_attempt=True,
        )
        return "retry_scheduled"

    async def _crawl_single_help_topic(self, topic: str, *, min_level: int = 0) -> bool:
        kw = topic.strip().upper()
        if not kw:
            return False
        cmd = _format_help_cmd(kw)
        if self.db.has_help_topic_body(kw) and self.db.has_command_capture(cmd):
            existing_body = self.db.get_help_topic_body(kw)
            if existing_body is not None:
                self.db.mark_command_help_verified(
                    kw, verified=(not _is_help_refusal_or_missing(existing_body)), help_keyword=kw
                )
            return False
        outcome = await self._fetch_and_store_help_topic(kw, min_level=min_level)
        return outcome == "captured"

    async def _crawl_commands(self) -> int:
        if self.db.has_command_capture("commands") or self.is_stopped():
            return 0
        lines = await self._send_gate("commands", "crawl:commands")
        if lines is None or (not lines and self._is_captures_failing()):
            return 0
        raw_block = "\n".join(lines)
        plain_lines = [strip_ansi(l) for l in lines]
        plain_block = "\n".join(plain_lines)
        self.db.save_command_capture("commands", raw_block, plain_block)

        entries = parse_commands_output(plain_lines)
        for e in entries:
            cmd_name = e["command_name"]
            min_lvl = e.get("min_level")
            hk = cmd_name.upper()
            existing_body = self.db.get_help_topic_body(hk)
            verified = (existing_body is not None) and (not _is_help_refusal_or_missing(existing_body))
            self.db.upsert_command_registry(
                command_name=cmd_name,
                category=e.get("category"),
                min_level=min_lvl,
                help_keyword=hk,
                help_verified=verified,
            )
            if existing_body is None:
                self.db.add_help_topic_stub_if_missing(hk, min_level=int(min_lvl or 0))
        if hasattr(self.world_intel, "extract_command_claims"):
            self.world_intel.extract_command_claims("commands", plain_block, entries=entries)
        return len(entries)

    async def _crawl_essential_help_topics(
        self, char_class: Optional[str], char_level: int, *, max_skill_helps: int = 5
    ) -> int:
        crawled = 0
        # 1. Current class help & capped unlocked skills first; queue remaining skill helps for background trickle
        if char_class:
            if await self._crawl_single_help_topic(char_class, min_level=0):
                crawled += 1
            unlocked = self.db.get_unlocked_skills(char_class, char_level)
            for idx, sk in enumerate(unlocked):
                if self.is_stopped():
                    return crawled
                sk_kw = str(sk["name"]).strip().upper()
                sk_lvl = int(sk.get("level") or 0)
                if idx < max_skill_helps:
                    if await self._crawl_single_help_topic(sk["name"], min_level=sk_lvl):
                        crawled += 1
                elif sk_kw:
                    self.db.add_help_topic_stub_if_missing(sk_kw, min_level=sk_lvl)

        # 2. Core survival/navigation/gameplay help topics needed to play
        for topic in ESSENTIAL_HELP_TOPICS:
            if self.is_stopped():
                return crawled
            if await self._crawl_single_help_topic(topic, min_level=0):
                crawled += 1
        return crawled

    async def _crawl_current_class_slist(self, char_class: Optional[str]) -> None:
        if not char_class:
            return
        pending = self.db.get_classes_to_crawl(char_class)
        target_rows = [r for r in pending if r["class_name"].lower() == char_class.lower()]
        for row in target_rows:
            if self.is_stopped():
                return
            await self._crawl_one_slist_row(row, char_class)

    async def run_essential_crawl(self) -> dict[str, int]:
        """Crawl only what is needed to start playing immediately, with persisted checkpoints."""
        if self._running or self.is_stopped():
            return self.db.get_table_counts_report()
        self._running = True
        try:
            state = self.db.get_character_state()
            char_level = int(state.get("level") or self.max_hlist_level)
            char_class = state.get("class_name")

            for idx, cls_name in enumerate(KNOWN_CLASSES):
                self.db.ensure_class_crawl_entry(cls_name, idx)

            # 1. `commands` (and `help class` only when char_class is unknown)
            commands_ok = True
            if not char_class and not self.is_stopped() and not self.db.has_command_capture("help class"):
                await self._crawl_help_class()
            if not self.is_stopped() and not self.db.has_command_capture("commands"):
                cmd_count = await self._crawl_commands()
                if cmd_count == 0 and not self.db.has_command_capture("commands"):
                    commands_ok = False

            # 2. Current character class skills FIRST (`slist <char_class>`)
            if not self.is_stopped():
                await self._crawl_current_class_slist(char_class)

            # 3. Core play helps + first few unlocked class skill helps (world indexes trickle in background)
            if not self.is_stopped():
                await self._crawl_essential_help_topics(char_class, char_level)

            # 4. Learn initial quest patterns from crawled essential helps
            if not self.is_stopped():
                from dod_bot_pkg.quests import learn_quest_patterns_from_help

                learn_quest_patterns_from_help(self.db)
                self.knowledge.extract_from_all_help_topics()
                slist_ok = True
                if char_class:
                    cls_row = self.db.conn.execute(
                        "SELECT status FROM class_crawl_status WHERE LOWER(class_name) = LOWER(?)",
                        (char_class,),
                    ).fetchone()
                    if cls_row and str(cls_row["status"] or "") == "error":
                        slist_ok = False
                essential_ok = bool(commands_ok and slist_ok)
                self.db.set_crawl_coverage(
                    "essential",
                    "done" if essential_ok else "incomplete",
                    max_level_covered=char_level,
                    notes=f"Essential crawl {'done' if essential_ok else 'incomplete'} for class={char_class or 'unknown'}",
                )
                self.db.set_kv("essential_crawl_done", essential_ok)

            report = self.db.get_table_counts_report()
            self.db.set_kv("last_essential_crawl_report", report)
            return report
        finally:
            self._running = False

    def has_pending_background_crawl(self) -> bool:
        if self.paused or self._is_captures_failing():
            return False
        state = self.db.get_character_state()
        char_level = int(state.get("level") or self.max_hlist_level)
        char_class = state.get("class_name")

        if not self.db.has_command_capture("help class"):
            return True
        if not self.db.has_command_capture("commands"):
            return True
        if self.db.get_classes_to_crawl(char_class):
            return True
        hlist_cov = self.db.get_crawl_coverage("hlist")
        hlist_state = self.db.get_kv("hlist_range_state", {}) or {}
        has_pending_ranges = bool(isinstance(hlist_state, dict) and hlist_state.get("pending_ranges"))
        hlist_status = str(hlist_cov.get("status") or "")
        if (
            has_pending_ranges
            or hlist_status not in ("done", "incomplete")
            or int(hlist_cov.get("max_level_covered", -1)) < char_level
        ):
            return True
        if self.db.get_help_topics_missing_body() or self.db.get_hlist_manifest_queue(limit=1):
            return True
        own_cls_names = [
            c for c in KNOWN_CLASSES if char_class and c.lower() == str(char_class).strip().lower()
        ]
        for name in list(KNOWN_RACES) + own_cls_names:
            cmd = _format_help_cmd(name)
            kw_up = name.upper()
            mrow = self.db.get_hlist_manifest_entry(kw_up)
            if mrow and str(mrow.get("status") or "") in {"captured", "immortal_only", "refused", "failed"}:
                continue
            if not (self.db.has_command_capture(cmd) and self.db.has_help_topic_body(kw_up)):
                return True
        for cmd in (*ESSENTIAL_INDEX_COMMANDS, *REMAINING_INDEX_COMMANDS):
            if not self.db.has_command_capture(cmd):
                return True
        return False

    async def crawl_remaining_step(self, max_items: int = 5) -> dict[str, Any]:
        """Advance background crawl incrementally during safe idle/rest windows."""
        if self._running or self.is_stopped():
            return {"advanced": 0, "done": not self.has_pending_background_crawl()}
        self._running = True
        advanced = 0
        try:
            state = self.db.get_character_state()
            char_level = int(state.get("level") or self.max_hlist_level)
            char_class = state.get("class_name")
            for idx, cls_name in enumerate(KNOWN_CLASSES):
                self.db.ensure_class_crawl_entry(cls_name, idx)

            # 0. `help class` & `commands` registry if not yet captured
            if not self.is_stopped() and advanced < max_items and not self.db.has_command_capture("help class"):
                await self._crawl_help_class()
                advanced += 1
            if not self.is_stopped() and advanced < max_items and not self.db.has_command_capture("commands"):
                await self._crawl_commands()
                advanced += 1

            # 1. Remaining class slists
            for row in self.db.get_classes_to_crawl(char_class):
                if advanced >= max_items or self.is_stopped():
                    return {"advanced": advanced, "done": False}
                await self._crawl_one_slist_row(row, char_class)
                advanced += 1

            # 2. `hlist 0 <max_level>` (resumable scrolling / range bisection)
            hlist_cov = self.db.get_crawl_coverage("hlist")
            hlist_state = self.db.get_kv("hlist_range_state", {}) or {}
            has_pending_ranges = bool(isinstance(hlist_state, dict) and hlist_state.get("pending_ranges"))
            hlist_status = str(hlist_cov.get("status") or "")
            if (
                not self.is_stopped()
                and advanced < max_items
                and (
                    has_pending_ranges
                    or hlist_status not in ("done", "incomplete")
                    or int(hlist_cov.get("max_level_covered", -1)) < char_level
                )
            ):
                hres = await self._crawl_hlist(char_level)
                if hres.get("received"):
                    advanced += 1

            # 3. Missing / retry-scheduled help bodies from hlist manifest & command_registry
            if not self.is_stopped() and advanced < max_items:
                queue = self.db.get_hlist_manifest_queue(limit=max(1, max_items - advanced))
                seen_q = {str(q["primary_keyword"]).upper() for q in queue}
                for item in self.db.get_help_topics_missing_body():
                    ikw = str(item["primary_keyword"]).upper()
                    if ikw not in seen_q:
                        queue.append(item)
                        seen_q.add(ikw)
                char_name = state.get("name")
                for item in queue:
                    if advanced >= max_items or self.is_stopped():
                        return {"advanced": advanced, "done": False}
                    kw = str(item["primary_keyword"]).upper()
                    outcome = await self._fetch_and_store_help_topic(
                        kw,
                        min_level=int(item.get("min_level") or 0),
                        aliases=_json_loads_safe(str(item.get("aliases_json") or "[]"), [kw]),
                        keywords_raw=str(item.get("keywords_raw") or kw),
                        char_name=char_name,
                        force_retry=(item.get("status") == "retry_scheduled"),
                    )
                    if outcome == "interrupted":
                        return {"advanced": advanced, "done": False}
                    if outcome != "skipped":
                        advanced += 1

            # 4. Race & own-class helps (never crawl other classes' helps)
            if not self.is_stopped() and advanced < max_items:
                own_cls_names = [
                    c for c in KNOWN_CLASSES if char_class and c.lower() == str(char_class).strip().lower()
                ]
                for name in list(KNOWN_RACES) + own_cls_names:
                    if advanced >= max_items or self.is_stopped():
                        return {"advanced": advanced, "done": False}
                    cmd = _format_help_cmd(name)
                    if self.db.has_command_capture(cmd) and self.db.has_help_topic_body(name.upper()):
                        continue
                    outcome = await self._fetch_and_store_help_topic(
                        name,
                        min_level=0,
                        char_name=state.get("char_name"),
                        index_immediately=True,
                    )
                    if outcome == "interrupted":
                        return {"advanced": advanced, "done": False}
                    if outcome in ("captured", "immortal_only", "refused"):
                        advanced += 1

            # 5. Remaining world indexes (`clans`, `socials`, plus any uncaptured essentials)
            if not self.is_stopped() and advanced < max_items:
                for cmd in (*ESSENTIAL_INDEX_COMMANDS, *REMAINING_INDEX_COMMANDS):
                    if advanced >= max_items or self.is_stopped():
                        return {"advanced": advanced, "done": False}
                    if self.db.has_command_capture(cmd) or self.gate.is_on_cooldown(f"crawl:idx:{cmd}"):
                        continue
                    await self._crawl_world_indexes(commands=(cmd,))
                    if self.db.has_command_capture(cmd):
                        advanced += 1

            done = not self.has_pending_background_crawl()
            if done and not self.is_stopped():
                from dod_bot_pkg.quests import learn_quest_patterns_from_help

                learn_quest_patterns_from_help(self.db)
                self.quest_catalog.scan_help_topics()
                self.knowledge.extract_from_all_help_topics()
                self.world_intel.index_all_help_topics(incremental=True)
                self.world_intel.ingest_structured_tables()
                if self.quest_report_path is not None:
                    self.quest_catalog.write_quest_report(self.quest_report_path)
                self.db.set_crawl_coverage(
                    "remaining", "done", max_level_covered=char_level, notes="Full background crawl done"
                )
            return {"advanced": advanced, "done": done}
        finally:
            self._running = False

    async def run_remaining_crawl(self) -> dict[str, int]:
        did_finalize = False
        while self.has_pending_background_crawl() and not self.is_stopped():
            res = await self.crawl_remaining_step(max_items=50)
            if res.get("done"):
                did_finalize = True
                break
            if res.get("advanced", 0) == 0:
                break
        if not did_finalize and not self.is_stopped():
            from dod_bot_pkg.quests import learn_quest_patterns_from_help

            learn_quest_patterns_from_help(self.db)
            self.quest_catalog.scan_help_topics()
            self.knowledge.extract_from_all_help_topics()
            self.world_intel.index_all_help_topics(incremental=True)
            self.world_intel.ingest_structured_tables()
            if self.quest_report_path is not None:
                self.quest_catalog.write_quest_report(self.quest_report_path)
        report = self.db.get_table_counts_report()
        self.db.set_kv("last_crawl_report", report)
        return report

    async def run_full_crawl(self) -> dict[str, int]:
        """Run essential crawl first, then remaining help crawl (resumable & idempotent)."""
        await self.run_essential_crawl()
        if not self.is_stopped():
            await self.run_remaining_crawl()
        return self.db.get_table_counts_report()

    async def _crawl_help_class(self) -> None:
        lines = await self._send_gate("help class", "crawl:help_class")
        if not lines:
            return
        plain_lines = [strip_ansi(l) for l in lines]
        self.db.save_command_capture("help class", "\n".join(lines), "\n".join(plain_lines))
        parsed = parse_help_class_block(plain_lines)
        if not parsed:
            for r, p in zip(lines, plain_lines):
                if p.strip():
                    self.db.log_unknown_line(r, p.strip(), "crawl_help_class")
        for idx, cls_name in parsed:
            self.db.ensure_class_crawl_entry(cls_name, idx)

    async def _crawl_one_slist_row(self, row: dict[str, Any], char_class: Optional[str]) -> None:
        cls_name = row["class_name"]
        is_own_class = bool(
            char_class and cls_name.strip().lower() == char_class.strip().lower()
        )
        lines = await self._send_gate(f"slist {cls_name}", f"crawl:slist:{cls_name.lower()}")
        if lines is None:
            if not self.is_stopped():
                self.db.set_class_crawl_status(
                    cls_name,
                    "error",
                    refusal_message="command_failed",
                    last_character_class=char_class,
                )
            return
        plain_lines = [strip_ansi(l) for l in lines]
        entries, unknown = parse_slist_block(cls_name, plain_lines)
        has_personal_current = bool(entries and any(bool(e.get("has_current")) for e in entries))
        from dod_bot_pkg.skills import split_class_names

        multi_class_char = len(split_class_names(char_class)) > 1
        if entries and has_personal_current and (not is_own_class or multi_class_char):
            self.db.set_class_crawl_status(
                cls_name,
                "refused_wrong_class",
                refusal_message="returned_character_slist_for_wrong_or_unknown_class",
                last_character_class=char_class,
            )
            self.db.log_unknown_line(
                f"slist {cls_name}",
                f"Refused personal Format-A slist output while crawling class '{cls_name}'",
                f"crawl_slist_wrong_class_{cls_name}",
            )
            return
        if entries:
            for e in entries:
                self.db.upsert_skill(
                    class_name=e["class"],
                    entry_type=e["type"],
                    level=e["level"],
                    name=e["name"],
                    adept_pct=e["adept_pct"],
                    min_pos=e.get("min_pos"),
                    required_style=e.get("required_style"),
                )
            self.db.set_class_crawl_status(
                cls_name, "done", last_character_class=char_class
            )
            if hasattr(self.world_intel, "extract_command_claims"):
                self.world_intel.extract_command_claims(
                    f"slist {cls_name}", "\n".join(plain_lines), entries=entries
                )
            for u in unknown:
                self.db.log_unknown_line(u, u, f"crawl_slist_{cls_name}")
        else:
            refusal_text = "\n".join(plain_lines).strip()
            status_val = "no_entries" if is_own_class else "refused_wrong_class"
            self.db.set_class_crawl_status(
                cls_name,
                status_val,
                refusal_message=refusal_text,
                last_character_class=char_class,
            )
            for r, p in zip(lines, plain_lines):
                if p.strip():
                    self.db.log_unknown_line(r, p.strip(), f"crawl_slist_refused_{cls_name}")

    async def _crawl_slists(self, char_class: Optional[str]) -> None:
        pending = self.db.get_classes_to_crawl(char_class)
        for row in pending:
            if self.is_stopped():
                return
            await self._crawl_one_slist_row(row, char_class)

    def _merge_aliases(self, existing: list[str], incoming: list[str]) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()
        for a in list(existing) + list(incoming):
            tok = str(a).strip().upper()
            if tok and tok not in seen:
                seen.add(tok)
                merged.append(tok)
        return merged

    async def _crawl_hlist(
        self,
        char_level: int,
        *,
        run_id: Optional[str] = None,
        char_name: Optional[str] = None,
        max_level_override: Optional[int] = None,
        refresh: bool = False,
        max_ranges: int = 256,
    ) -> dict[str, Any]:
        target_max = int(max_level_override if max_level_override is not None else self.max_hlist_level)
        rid = run_id or self._active_hlist_run_id or f"hlist_{uuid.uuid4().hex[:12]}"
        self._active_hlist_run_id = rid
        saved_state = self.db.get_kv("hlist_range_state", None)
        can_resume = (
            not refresh
            and isinstance(saved_state, dict)
            and int(saved_state.get("target_max", -1)) == target_max
            and bool(saved_state.get("pending_ranges"))
        )
        if can_resume:
            pending_ranges = [
                [int(r[0]), int(r[1])]
                for r in (saved_state.get("pending_ranges") or [])
                if isinstance(r, (list, tuple)) and len(r) == 2
            ]
            completed_ranges = list(saved_state.get("completed_ranges") or [])
            blocked_ranges = list(saved_state.get("blocked_ranges") or [])
            seen_sigs = dict(saved_state.get("seen_signatures") or {})
            declared_root_total = int(saved_state.get("declared_root_total") or 0)
            duplicates_deduped = int(saved_state.get("duplicates_deduped") or 0)
            truncated_chunks = int(saved_state.get("truncated_chunks") or 0)
            covered_max = int(saved_state.get("covered_max") or char_level)
            if saved_state.get("run_id") and run_id is None:
                rid = str(saved_state["run_id"])
                self._active_hlist_run_id = rid
        else:
            pending_ranges = [[0, target_max]]
            completed_ranges = []
            blocked_ranges = []
            seen_sigs = {}
            declared_root_total = 0
            duplicates_deduped = 0
            truncated_chunks = 0
            covered_max = char_level

        def _save_state(status_val: str, last_cmd: str = f"hlist 0 {target_max}") -> None:
            self.db.set_kv(
                "hlist_range_state",
                {
                    "run_id": rid,
                    "target_max": target_max,
                    "status": status_val,
                    "pending_ranges": pending_ranges,
                    "completed_ranges": completed_ranges,
                    "blocked_ranges": blocked_ranges,
                    "seen_signatures": seen_sigs,
                    "declared_root_total": declared_root_total,
                    "duplicates_deduped": duplicates_deduped,
                    "truncated_chunks": truncated_chunks,
                    "covered_max": covered_max,
                    "last_cmd": last_cmd,
                },
            )

        self.db.start_hlist_crawl_run(
            rid,
            source_command=f"hlist 0 {target_max}",
            expected_total=declared_root_total,
            char_name=char_name,
            char_level=char_level,
        )
        self.db.set_crawl_coverage("hlist", "in_progress", max_level_covered=covered_max)
        _save_state("in_progress")

        received_any = False
        new_topics_total = 0
        interrupted_flag = False
        steps = 0

        while pending_ranges and steps < max(1, int(max_ranges)):
            if self.is_stopped():
                interrupted_flag = True
                break
            lo, hi = pending_ranges[0]
            cmd = f"hlist {lo} {hi}"
            steps += 1
            lines = await self._send_gate(cmd, f"crawl:hlist:{lo}_{hi}")
            if lines is None or (not lines and self.is_stopped()):
                interrupted_flag = True
                break
            received_any = True
            pending_ranges.pop(0)

            filtered_raw = _strip_pager_lines(lines)
            raw_block = "\n".join(filtered_raw)
            plain_lines = [strip_ansi(l) for l in filtered_raw]
            plain_block = "\n".join(plain_lines)
            self.db.save_command_capture(cmd, raw_block, plain_block)

            has_footer = _has_hlist_footer(plain_lines)
            declared_total = _extract_hlist_declared_total(plain_lines)
            if lo == 0 and hi == target_max:
                declared_root_total = max(declared_root_total, declared_total)
            elif declared_root_total == 0 and declared_total > 0:
                declared_root_total = declared_total

            lvl_range, entries, unknown = parse_hlist_block(plain_lines)
            for u in unknown:
                self.db.log_unknown_line(u, u, "crawl_hlist")
            if lvl_range is not None:
                covered_max = max(covered_max, int(lvl_range[1]))

            range_keys: set[str] = set()
            range_new_count = 0
            sig_parts: list[str] = []
            for e in entries:
                kw = str(e["primary_keyword"]).strip().upper()
                if not kw:
                    continue
                sig_parts.append(f"{int(e.get('min_level') or 0)}:{kw}")
                if kw in range_keys:
                    duplicates_deduped += 1
                else:
                    range_keys.add(kw)

                existing_manifest = self.db.get_hlist_manifest_entry(kw)
                merged_aliases = list(e.get("aliases") or [kw])
                if existing_manifest is not None:
                    duplicates_deduped += 1
                    old_aliases = _json_loads_safe(str(existing_manifest.get("aliases_json") or "[]"), [kw])
                    merged_aliases = self._merge_aliases(old_aliases, merged_aliases)
                else:
                    range_new_count += 1
                    new_topics_total += 1

                self.db.upsert_help_topic(
                    primary_keyword=kw,
                    min_level=e["min_level"],
                    aliases=merged_aliases,
                    keywords_raw=e["keywords_raw"],
                    hlist_level_seen=char_level,
                )
                self.db.upsert_hlist_manifest_entry(
                    kw,
                    min_level=int(e["min_level"] or 0),
                    aliases=merged_aliases,
                    keywords_raw=e["keywords_raw"],
                    hlist_level_seen=char_level,
                    hlist_run_id=rid,
                    source_command=cmd,
                    max_attempts=self.max_help_attempts,
                )
                existing_body = self.db.get_help_topic_body(kw)
                if existing_body is not None and _classify_help_response(existing_body) == "captured":
                    row_raw = self.db.conn.execute(
                        "SELECT body_raw_ansi FROM help_topics WHERE primary_keyword = ?", (kw,)
                    ).fetchone()
                    sha = self.world_intel.archive_verbatim_help_entry(
                        kw,
                        row_raw["body_raw_ansi"] if (row_raw and row_raw["body_raw_ansi"] is not None) else existing_body,
                        existing_body,
                        captured_by_char=char_name,
                        source_command=_format_help_cmd(kw),
                    )
                    self.db.update_hlist_manifest_status(kw, "captured", body_sha256=sha)

            sig = hashlib.sha256("\n".join(sorted(sig_parts)).encode("utf-8")).hexdigest()[:16]
            missing_footer = (not has_footer) and bool(plain_lines)
            short_vs_declared = (declared_total > len(range_keys)) or (
                lo == 0 and hi == target_max and declared_root_total > len(range_keys)
            )
            empty_no_footer = (len(entries) == 0) and (not has_footer)
            needs_bisect = missing_footer or short_vs_declared or empty_no_footer

            if needs_bisect:
                truncated_chunks += 1
                prev_sig = seen_sigs.get(sig) if isinstance(seen_sigs.get(sig), dict) else {}
                sig_hits = int(prev_sig.get("hits") or (1 if sig in seen_sigs else 0)) + 1
                if sig in seen_sigs and range_new_count == 0 and (short_vs_declared or sig_hits >= 3):
                    # Server ignored level sub-range (returned identical truncated list): do not loop infinitely
                    blocked_ranges.append([lo, hi])
                    blocked_ranges.extend(pending_ranges)
                    pending_ranges.clear()
                    _save_state("incomplete", cmd)
                    break
                seen_sigs[sig] = {"range": [lo, hi], "count": len(range_keys), "hits": sig_hits}
                if lo < hi:
                    mid = (lo + hi) // 2
                    pending_ranges = [[lo, mid], [mid + 1, hi]] + pending_ranges
                else:
                    blocked_ranges.append([lo, hi])
            else:
                prev_sig = seen_sigs.get(sig) if isinstance(seen_sigs.get(sig), dict) else {}
                seen_sigs[sig] = {
                    "range": [lo, hi],
                    "count": len(range_keys),
                    "hits": int(prev_sig.get("hits") or 0) + 1,
                }
                completed_ranges.append([lo, hi])

            _save_state("interrupted" if self.is_stopped() else "in_progress", cmd)

        manifest_total = int(
            self.db.conn.execute("SELECT COUNT(*) AS c FROM hlist_manifest").fetchone()["c"]
        )
        expected = max(manifest_total, declared_root_total)
        gap = max(0, expected - manifest_total)
        if interrupted_flag or (not received_any and self.is_stopped()):
            cov_status = "interrupted"
            run_status = "interrupted"
        elif pending_ranges or blocked_ranges or gap > 0:
            cov_status = "incomplete"
            run_status = "incomplete"
        else:
            cov_status = "done"
            run_status = "running"  # topic bodies still fetched next
        _save_state(cov_status)
        gap_note = f" gap={gap}" if gap > 0 else ""
        dup_note = f" deduped={duplicates_deduped}" if duplicates_deduped > 0 else ""
        trunc_note = f" truncated_chunks={truncated_chunks}" if truncated_chunks > 0 else ""
        note_msg = (
            f"Listed {manifest_total} unique topics "
            f"(declared_total={declared_root_total}{gap_note}{dup_note}{trunc_note})"
        )
        self.db.update_hlist_crawl_run(
            rid,
            expected_total=expected,
            status=run_status if cov_status != "done" else None,
            notes=note_msg,
        )
        self.db.set_crawl_coverage(
            "hlist",
            cov_status,
            max_level_covered=covered_max,
            notes=note_msg,
        )
        return {
            "run_id": rid,
            "listed": manifest_total,
            "new_topics": new_topics_total,
            "declared_total": declared_root_total,
            "received": received_any,
            "interrupted": interrupted_flag,
            "pending_ranges": len(pending_ranges),
            "blocked_ranges": len(blocked_ranges),
            "duplicates_deduped": duplicates_deduped,
            "truncated_chunks": truncated_chunks,
            "coverage_status": cov_status,
        }

    async def _crawl_missing_help_bodies(
        self,
        *,
        limit: Optional[int] = None,
        char_name: Optional[str] = None,
        now_ts: Optional[float] = None,
        index_immediately: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, int]:
        stats = {
            "captured": 0,
            "immortal_only": 0,
            "refused": 0,
            "retry_scheduled": 0,
            "failed": 0,
            "skipped": 0,
            "interrupted": 0,
        }
        batch_cap = int(limit) if limit is not None else 5000
        if force_refresh:
            queue = [
                dict(row)
                for row in self.db.conn.execute(
                    "SELECT * FROM hlist_manifest ORDER BY min_level, primary_keyword"
                ).fetchall()
            ][:batch_cap]
        else:
            queue = self.db.get_hlist_manifest_queue(now_ts=now_ts, limit=batch_cap, include_retries=True)
        seen_q = {str(q["primary_keyword"]).upper() for q in queue}
        for item in self.db.get_help_topics_missing_body():
            ikw = str(item["primary_keyword"]).upper()
            if ikw not in seen_q:
                queue.append(item)
                seen_q.add(ikw)
        processed = 0
        for item in queue:
            if processed >= batch_cap:
                break
            if self.is_stopped():
                stats["interrupted"] += 1
                break
            kw = str(item["primary_keyword"]).upper()
            outcome = await self._fetch_and_store_help_topic(
                kw,
                min_level=int(item.get("min_level") or 0),
                aliases=_json_loads_safe(str(item.get("aliases_json") or "[]"), [kw]),
                keywords_raw=str(item.get("keywords_raw") or kw),
                char_name=char_name,
                force_retry=(force_refresh or item.get("status") == "retry_scheduled"),
                force_refresh=force_refresh,
                index_immediately=index_immediately,
            )
            stats[outcome] = stats.get(outcome, 0) + 1
            if outcome == "interrupted":
                break
            if outcome != "skipped":
                processed += 1
        return stats

    async def crawl_hlist_complete(
        self,
        *,
        max_level: Optional[int] = None,
        refresh_hlist: bool = False,
        max_fetches: Optional[int] = None,
        char_name: Optional[str] = None,
        char_level: Optional[int] = None,
        now_ts: Optional[float] = None,
        index_after: bool = True,
    ) -> dict[str, Any]:
        """Run or resume an exhaustive HLIST + HELP crawl with completeness accounting.
        Idempotent across restarts and safe against interruptions via `#botstop`."""
        state = self.db.get_character_state()
        eff_char = char_name or state.get("name")
        eff_level = int(char_level if char_level is not None else (state.get("level") or self.max_hlist_level))
        prior_report = self.db.get_hlist_completeness_report(include_missing_limit=1)
        latest = prior_report.get("latest_run")
        run_id = (
            str(latest["run_id"])
            if (latest and latest.get("status") in {"running", "interrupted", "incomplete"} and not refresh_hlist)
            else f"hlist_{uuid.uuid4().hex[:12]}"
        )
        self._active_hlist_run_id = run_id

        saved_range_state = self.db.get_kv("hlist_range_state", None)
        has_unfinished_ranges = bool(
            isinstance(saved_range_state, dict) and saved_range_state.get("pending_ranges")
        )
        if refresh_hlist or prior_report["manifest_total"] == 0 or has_unfinished_ranges:
            hlist_res = await self._crawl_hlist(
                eff_level,
                run_id=run_id,
                char_name=eff_char,
                max_level_override=max_level,
                refresh=bool(refresh_hlist),
            )
        else:
            hlist_res = None
            self.db.start_hlist_crawl_run(
                run_id,
                expected_total=prior_report["expected_total"],
                char_name=eff_char,
                char_level=eff_level,
            )

        if refresh_hlist:
            # Preserve previous repository/egg bodies in the immutable archive,
            # then force a live refetch without deleting the current fallback.
            existing_bodies = self.db.conn.execute(
                """
                SELECT h.primary_keyword, h.body_raw_ansi, h.body_plain
                FROM help_topics h
                JOIN hlist_manifest m ON m.primary_keyword = h.primary_keyword
                WHERE h.body_plain IS NOT NULL AND TRIM(h.body_plain) <> ''
                """
            ).fetchall()
            for row in existing_bodies:
                kw = str(row["primary_keyword"] or "").strip().upper()
                raw = str(row["body_raw_ansi"] or row["body_plain"] or "")
                plain = str(row["body_plain"] or strip_ansi(raw))
                if kw and _classify_help_response(plain) == "captured":
                    self.world_intel.archive_verbatim_help_entry(
                        kw,
                        raw,
                        plain,
                        captured_by_char=eff_char,
                        source_command=_format_help_cmd(kw),
                    )
            self.db.conn.execute(
                "UPDATE hlist_manifest SET attempts = 0, last_error = NULL, "
                "next_retry_at = NULL, last_attempt_at = NULL"
            )
            self.db.conn.commit()

        fetch_stats = await self._crawl_missing_help_bodies(
            limit=max_fetches,
            char_name=eff_char,
            now_ts=now_ts,
            index_immediately=not index_after,
            force_refresh=refresh_hlist,
        )
        if index_after and not self.is_stopped():
            self.world_intel.index_all_help_topics(incremental=True)
            self.world_intel.reconcile_maps_with_live_rooms()

        report = self.get_completeness_report()
        was_interrupted = bool(
            self.is_stopped()
            or fetch_stats["interrupted"] > 0
            or (hlist_res and hlist_res.get("interrupted"))
        )
        run_status = (
            "complete"
            if report["is_complete"]
            else ("interrupted" if was_interrupted else "incomplete")
        )
        self.db.update_hlist_crawl_run(run_id, status=run_status, completed=report["is_complete"])
        report = self.get_completeness_report()
        report["run_id"] = run_id
        report["fetch_stats"] = fetch_stats
        if hlist_res is not None:
            report["hlist_crawl"] = hlist_res
        return report

    def get_completeness_report(self, *, include_missing_limit: int = 200) -> dict[str, Any]:
        report = self.db.get_hlist_completeness_report(include_missing_limit=include_missing_limit)
        integrity = self.world_intel.verify_help_archive_integrity()
        report["archive_integrity_ok"] = integrity["integrity_ok"]
        report["archive_checked_rows"] = integrity["checked"]
        report["archive_corrupted_count"] = integrity["corrupted_count"]
        return report

    async def _crawl_race_and_class_helps(self) -> None:
        targets = list(KNOWN_RACES) + list(KNOWN_CLASSES)
        char_name = self.db.get_character_state().get("char_name")
        for name in targets:
            if self.is_stopped():
                return
            cmd = _format_help_cmd(name)
            if self.db.has_command_capture(cmd) and self.db.has_help_topic_body(name.upper()):
                continue
            outcome = await self._fetch_and_store_help_topic(
                name,
                min_level=0,
                char_name=char_name,
                index_immediately=True,
            )
            if outcome == "interrupted":
                return

    async def _crawl_world_indexes(
        self, commands: tuple[str, ...] = ("areas", "deities", "quests", "clans", "socials")
    ) -> None:
        for cmd in commands:
            if self.is_stopped():
                return
            if self.db.has_command_capture(cmd):
                continue
            lines = await self._send_gate(cmd, f"crawl:index:{cmd}")
            if lines is None:
                continue
            raw_block = "\n".join(lines)
            plain_lines = [strip_ansi(l) for l in lines]
            plain_block = "\n".join(plain_lines)
            self.db.save_command_capture(cmd, raw_block, plain_block)

            if cmd == "socials":
                socials, unknown = parse_socials_headers(plain_lines)
                for s in socials:
                    self.db.upsert_social_header(s)
                for u in unknown:
                    self.db.log_unknown_line(u, u, "crawl_socials")
            else:
                self._ingest_generic_index_lines(cmd, lines, plain_lines)

    def _ingest_generic_index_lines(
        self, cmd: str, raw_lines: list[str], plain_lines: list[str]
    ) -> None:
        for raw, plain in zip(raw_lines, plain_lines):
            s = strip_ansi(plain).strip()
            if not s or set(s) <= set("-=_*+| "):
                continue
            if cmd == "areas":
                low = s.lower()
                if "author" in low and "area" in low and "recommended" in low:
                    continue
                m_pipe = re.match(
                    r"^([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*-\s*(\d+)\s*\|?\s*$",
                    s,
                )
                if m_pipe:
                    rec_min = int(m_pipe.group(4))
                    rec_max = int(m_pipe.group(5))
                    self.db.upsert_area(
                        name=m_pipe.group(2).strip(),
                        raw_line=s,
                        level_range=f"{rec_min}-{rec_max}",
                        author=m_pipe.group(1).strip(),
                        avg_mob_level=int(m_pipe.group(3)),
                        rec_min_level=rec_min,
                        rec_max_level=rec_max,
                    )
                    continue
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
                if len(s.split()) <= 4 and not s.endswith(":"):
                    self.db.upsert_simple_entity(cmd, s, s)
                else:
                    self.db.log_unknown_line(raw, s, f"crawl_{cmd}")
        if cmd == "areas" and hasattr(self.world_intel, "extract_command_claims"):
            self.world_intel.extract_command_claims("areas", "\n".join(plain_lines))
