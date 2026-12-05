"""Autonomous, resumable database crawlers for Dawn of Demise (Python 3.10+ stdlib only).

All commands are routed strictly through CommandGate (Global Rule 1).
Resumable across restarts via SQLite checkpoints in `dod_master.db`.
"""

from __future__ import annotations

import json
import logging
import re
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


def _is_help_refusal_or_missing(plain_block: str) -> bool:
    low = strip_ansi(plain_block).strip().lower()
    if not low:
        return True
    return any(tok in low for tok in _HELP_REFUSAL_SUBSTRINGS)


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
        self.knowledge = KnowledgeManager(db)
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

    async def _crawl_single_help_topic(self, topic: str, *, min_level: int = 0) -> bool:
        kw = topic.strip().upper()
        if not kw:
            return False
        cmd = _format_help_cmd(kw)
        if self.db.has_help_topic_body(kw) or self.db.has_command_capture(cmd):
            existing_body = self.db.get_help_topic_body(kw)
            if existing_body is not None:
                self.db.mark_command_help_verified(
                    kw, verified=(not _is_help_refusal_or_missing(existing_body)), help_keyword=kw
                )
            return False
        lines = await self._send_gate(cmd, f"crawl:help:{kw.lower()}")
        if lines is None or (not lines and self._is_captures_failing()):
            return False
        raw_block = "\n".join(lines)
        plain_lines = [strip_ansi(l) for l in lines]
        plain_block = "\n".join(plain_lines)
        refused = _is_help_refusal_or_missing(plain_block)
        self.db.save_command_capture(cmd, raw_block, plain_block)
        self.db.upsert_help_topic(
            primary_keyword=kw,
            min_level=min_level,
            aliases=[kw],
            keywords_raw=kw,
            body_raw_ansi=raw_block,
            body_plain=plain_block,
        )
        self.db.mark_command_help_verified(kw, verified=(not refused), help_keyword=kw)
        return True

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
            if not char_class and not self.is_stopped() and not self.db.has_command_capture("help class"):
                await self._crawl_help_class()
            if not self.is_stopped() and not self.db.has_command_capture("commands"):
                await self._crawl_commands()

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
                self.db.set_crawl_coverage(
                    "essential",
                    "done",
                    max_level_covered=char_level,
                    notes=f"Essential crawl done for class={char_class or 'unknown'}",
                )
                self.db.set_kv("essential_crawl_done", True)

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
        if hlist_cov.get("status") != "done" or int(hlist_cov.get("max_level_covered", -1)) < char_level:
            return True
        if self.db.get_help_topics_missing_body():
            return True
        own_cls_names = [
            c for c in KNOWN_CLASSES if char_class and c.lower() == str(char_class).strip().lower()
        ]
        for name in list(KNOWN_RACES) + own_cls_names:
            cmd = _format_help_cmd(name)
            if not (self.db.has_command_capture(cmd) and self.db.has_help_topic_body(name.upper())):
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

            # 2. `hlist 0 <max_level>`
            hlist_cov = self.db.get_crawl_coverage("hlist")
            if (
                not self.is_stopped()
                and advanced < max_items
                and (
                    hlist_cov.get("status") != "done"
                    or int(hlist_cov.get("max_level_covered", -1)) < char_level
                )
            ):
                await self._crawl_hlist(char_level)
                advanced += 1

            # 3. Missing help bodies from hlist & command_registry
            if not self.is_stopped() and advanced < max_items:
                missing = self.db.get_help_topics_missing_body()
                for item in missing:
                    if advanced >= max_items or self.is_stopped():
                        return {"advanced": advanced, "done": False}
                    kw = item["primary_keyword"]
                    cmd = _format_help_cmd(kw)
                    lines = await self._send_gate(cmd, f"crawl:help:{kw.lower()}")
                    advanced += 1
                    if lines is None:
                        continue
                    plain_lines = [strip_ansi(l) for l in lines]
                    plain_block = "\n".join(plain_lines)
                    refused = _is_help_refusal_or_missing(plain_block)
                    self.db.save_command_capture(cmd, "\n".join(lines), plain_block)
                    self.db.upsert_help_topic(
                        primary_keyword=kw,
                        min_level=item["min_level"],
                        aliases=_json_loads_safe(item["aliases_json"], [kw]),
                        keywords_raw=kw,
                        body_raw_ansi="\n".join(lines),
                        body_plain=plain_block,
                    )
                    self.db.mark_command_help_verified(kw, verified=(not refused), help_keyword=kw)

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
                    lines = await self._send_gate(cmd, f"crawl:help:{name.lower()}")
                    advanced += 1
                    if lines is None:
                        continue
                    raw_block = "\n".join(lines)
                    plain_block = "\n".join(strip_ansi(l) for l in lines)
                    self.db.save_command_capture(cmd, raw_block, plain_block)
                    self.db.upsert_help_topic(
                        primary_keyword=name.upper(),
                        min_level=0,
                        aliases=[name.upper()],
                        keywords_raw=name.upper(),
                        body_raw_ansi=raw_block,
                        body_plain=plain_block,
                    )

            # 5. Remaining world indexes (`clans`, `socials`, plus any uncaptured essentials)
            if not self.is_stopped() and advanced < max_items:
                for cmd in (*ESSENTIAL_INDEX_COMMANDS, *REMAINING_INDEX_COMMANDS):
                    if advanced >= max_items or self.is_stopped():
                        return {"advanced": advanced, "done": False}
                    if self.db.has_command_capture(cmd):
                        continue
                    await self._crawl_world_indexes(commands=(cmd,))
                    advanced += 1

            done = not self.has_pending_background_crawl()
            if done and not self.is_stopped():
                from dod_bot_pkg.quests import learn_quest_patterns_from_help

                learn_quest_patterns_from_help(self.db)
                self.quest_catalog.scan_help_topics()
                self.knowledge.extract_from_all_help_topics()
                if self.quest_report_path is not None:
                    self.quest_catalog.write_quest_report(self.quest_report_path)
                self.db.set_crawl_coverage(
                    "remaining", "done", max_level_covered=char_level, notes="Full background crawl done"
                )
            return {"advanced": advanced, "done": done}
        finally:
            self._running = False

    async def run_remaining_crawl(self) -> dict[str, int]:
        while self.has_pending_background_crawl() and not self.is_stopped():
            res = await self.crawl_remaining_step(max_items=50)
            if res.get("done") or res.get("advanced", 0) == 0:
                break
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

    async def _crawl_hlist(self, char_level: int) -> None:
        self.db.set_crawl_coverage("hlist", "in_progress", max_level_covered=char_level)
        lines = await self._send_gate(
            f"hlist 0 {self.max_hlist_level}", f"crawl:hlist:{char_level}"
        )
        if lines is None:
            return
        plain_lines = [strip_ansi(l) for l in lines]
        lvl_range, entries, unknown = parse_hlist_block(plain_lines)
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
        for item in missing:
            if self.is_stopped():
                return
            kw = item["primary_keyword"]
            cmd = _format_help_cmd(kw)
            lines = await self._send_gate(cmd, f"crawl:help:{kw.lower()}")
            if lines is None:
                continue
            plain_lines = [strip_ansi(l) for l in lines]
            plain_block = "\n".join(plain_lines)
            refused = _is_help_refusal_or_missing(plain_block)
            self.db.save_command_capture(cmd, "\n".join(lines), plain_block)
            self.db.upsert_help_topic(
                primary_keyword=kw,
                min_level=item["min_level"],
                aliases=_json_loads_safe(item["aliases_json"], [kw]),
                keywords_raw=kw,
                body_raw_ansi="\n".join(lines),
                body_plain=plain_block,
            )
            self.db.mark_command_help_verified(kw, verified=(not refused), help_keyword=kw)

    async def _crawl_race_and_class_helps(self) -> None:
        targets = list(KNOWN_RACES) + list(KNOWN_CLASSES)
        for name in targets:
            if self.is_stopped():
                return
            cmd = _format_help_cmd(name)
            if self.db.has_command_capture(cmd) and self.db.has_help_topic_body(name.upper()):
                continue
            lines = await self._send_gate(cmd, f"crawl:help:{name.lower()}")
            if lines is None:
                continue
            raw_block = "\n".join(lines)
            plain_block = "\n".join(strip_ansi(l) for l in lines)
            self.db.save_command_capture(cmd, raw_block, plain_block)
            self.db.upsert_help_topic(
                primary_keyword=name.upper(),
                min_level=0,
                aliases=[name.upper()],
                keywords_raw=name.upper(),
                body_raw_ansi=raw_block,
                body_plain=plain_block,
            )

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
