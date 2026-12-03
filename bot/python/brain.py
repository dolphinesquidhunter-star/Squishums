"""Asyncio brain for Dawn of Demise (Python 3.10+).

Listens on TCP 127.0.0.1:4765 for JSON lines from Mudlet 5.0.2.
Responsibilities:
- Instant #botstop halt handling (clears queues, aborts active crawl/map captures).
- Dual-format logging (raw ANSI + stripped text) to SQLite `dod_master.db`.
- Unknown-line capture to `unknown_lines` (never invents mechanics).
- Non-combat jitter pacing (0.8s - 2.5s) and zero-delay combat dispatch.
- Vampire / Demon `bp` critical safety guard (bp == 0 is fatal).
- Autonomous, resumable database crawlers + vnum-based world mapper.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any, Optional

from config import BotConfig
from crawler import MasterCrawler
from db import BotDatabase
from mapper import WorldMapper
from parser import ParsedEvent, StreamParser

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("dod_brain")


class SafetyGuard:
    """Evaluates survival invariants using verified character state."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config

    def evaluate_bp(self, state: dict[str, Any]) -> str:
        """Return 'ok', 'refill_needed', or 'critical_flee' for Demon/Vampire."""
        res_type = state.get("resource_type")
        cls = (state.get("class_name") or "").lower()
        uses_bp = res_type == "bp" or cls in ("vampire", "demon")
        if not uses_bp:
            return "ok"

        bp_cur = state.get("resource_cur")
        bp_max = state.get("resource_max")
        if bp_cur is None or bp_max is None or bp_max <= 0:
            return "ok"

        pct = bp_cur / bp_max
        if bp_cur <= self.config.bp_absolute_floor or pct <= self.config.bp_critical_flee_pct:
            return "critical_flee"
        if pct <= self.config.bp_refill_threshold_pct:
            return "refill_needed"
        return "ok"


class BotBrain:
    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.db = BotDatabase(config.db_path)
        self.parser = StreamParser()
        self.guard = SafetyGuard(config)

        self.writer: Optional[asyncio.StreamWriter] = None
        self.kill_switch_active: bool = True  # Require explicit #botstart from Mudlet
        self.combat_queue: asyncio.Queue[str] = asyncio.Queue()
        self.normal_queue: asyncio.Queue[str] = asyncio.Queue()
        self._dispatcher_task: Optional[asyncio.Task[None]] = None
        self._crawl_task: Optional[asyncio.Task[None]] = None

        self.crawler = MasterCrawler(
            db=self.db,
            send_cmd=self._enqueue_crawl_cmd,
            is_stopped=lambda: self.kill_switch_active,
        )
        self.mapper = WorldMapper(
            db=self.db,
            run_cmd=self._run_mapper_cmd,
            is_stopped=lambda: self.kill_switch_active,
            emit_mudlet=self._write_json,
        )

    async def _enqueue_crawl_cmd(self, cmd: str) -> None:
        await self.send_cmd(cmd, combat=False)

    async def _run_mapper_cmd(self, cmd: str) -> tuple[list[str], Optional[int]]:
        cap = await self.crawler.run_command_and_capture(cmd, timeout=20.0)
        vnum = self.db.get_character_state().get("room_vnum")
        if not cap:
            return [], vnum
        return cap.plain_lines, vnum

    def engage_botstop(self, reason: str) -> None:
        self.kill_switch_active = True
        self._drain_queue(self.combat_queue)
        self._drain_queue(self.normal_queue)
        self.crawler.abort_capture()
        self.db.set_kv("kill_switch_active", True)
        logger.warning("KILL SWITCH ENGAGED (%s) — all queues cleared.", reason)

    @staticmethod
    def _drain_queue(q: asyncio.Queue[str]) -> None:
        while not q.empty():
            try:
                q.get_nowait()
                q.task_done()
            except asyncio.QueueEmpty:
                break

    async def send_cmd(self, cmd: str, combat: bool = False) -> None:
        if self.kill_switch_active:
            logger.debug("Blocked send while kill switch active: %s", cmd)
            return
        if combat:
            await self.combat_queue.put(cmd)
        else:
            await self.normal_queue.put(cmd)

    async def _write_json(self, payload: dict[str, Any]) -> None:
        if self.writer is None or self.writer.is_closing():
            return
        data = (json.dumps(payload) + "\n").encode("utf-8")
        self.writer.write(data)
        await self.writer.drain()

    async def dispatcher_loop(self) -> None:
        """Dispatch combat commands immediately; pace non-combat commands with jitter."""
        while True:
            if self.kill_switch_active or self.writer is None:
                await asyncio.sleep(0.05)
                continue

            if not self.combat_queue.empty():
                cmd = await self.combat_queue.get()
                if not self.kill_switch_active:
                    await self._write_json({"cmd": cmd})
                self.combat_queue.task_done()
                continue

            if not self.normal_queue.empty():
                cmd = await self.normal_queue.get()
                if not self.kill_switch_active:
                    jitter = random.uniform(
                        self.config.non_combat_min_delay,
                        self.config.non_combat_max_delay,
                    )
                    await asyncio.sleep(jitter)
                    if not self.kill_switch_active:
                        await self._write_json({"cmd": cmd})
                self.normal_queue.task_done()
                continue

            await asyncio.sleep(0.02)

    async def _startup_sequence(self) -> None:
        await self.crawler.run_full_crawl()
        if not self.kill_switch_active:
            await self.mapper.explore(max_steps=100)

    def start_autonomous_crawl_if_ready(self) -> None:
        if self.kill_switch_active or self.writer is None:
            return
        state = self.db.get_character_state()
        if state.get("in_combat"):
            return
        if self._crawl_task is not None and not self._crawl_task.done():
            return
        self._crawl_task = asyncio.create_task(self._startup_sequence())

    def handle_parsed_event(self, evt: ParsedEvent) -> None:
        state = self.db.get_character_state()
        room_vnum = state.get("room_vnum")
        room_key = state.get("room_key")
        in_combat = bool(state.get("in_combat"))
        prev_hp = state.get("hp_cur")

        if evt.kind in ("prompt_standard", "prompt_combat"):
            d = evt.data
            updates: dict[str, Any] = {
                "hp_cur": d["hp_cur"],
                "hp_max": d["hp_max"],
                "in_combat": 1 if d["in_combat"] else 0,
            }
            if "resource_type" in d:
                updates["resource_type"] = d["resource_type"]
                updates["resource_cur"] = d["resource_cur"]
                updates["resource_max"] = d["resource_max"]
            if "bp_cur" in d and (state.get("class_name") or "").lower() in ("vampire", "demon"):
                updates["resource_type"] = "bp"
                updates["resource_cur"] = d["bp_cur"]
                updates["resource_max"] = d["bp_max"]
            if "mv_cur" in d:
                updates["mv_cur"] = d["mv_cur"]
            if "mv_max" in d:
                updates["mv_max"] = d["mv_max"]
            if "room_vnum" in d:
                updates["room_vnum"] = d["room_vnum"]
            if "alignment" in d:
                updates["alignment"] = d["alignment"]
            if "xp_cur" in d:
                updates["xp_cur"] = d["xp_cur"]
            if "xp_needed" in d:
                updates["xp_needed"] = d["xp_needed"]
            if "time_of_day" in d:
                updates["time_of_day"] = d["time_of_day"]
            if "opponent_condition" in d:
                updates["opponent_condition"] = d["opponent_condition"]

            self.db.update_character_vitals(**updates)
            new_state = self.db.get_character_state()

            if prev_hp is not None and d["in_combat"]:
                self.mapper.record_combat_damage_check(
                    room_key=room_key,
                    hp_before=int(prev_hp),
                    hp_after=int(d["hp_cur"]),
                    hp_max=int(d["hp_max"]),
                    died=(int(d["hp_cur"]) <= 0),
                )

            bp_status = self.guard.evaluate_bp(new_state)
            if bp_status == "critical_flee":
                logger.critical(
                    "CRITICAL BP LEVEL (%s/%s). Halting non-combat actions!",
                    new_state.get("resource_cur"),
                    new_state.get("resource_max"),
                )
            return

        if evt.kind == "hlist_entry":
            d = evt.data
            self.db.upsert_help_topic(
                primary_keyword=d["primary_keyword"],
                min_level=d["min_level"],
                aliases=d["keyword_list"],
                keywords_raw=d["keywords"],
            )
            return

        if evt.kind == "slist_entry":
            d = evt.data
            self.db.upsert_skill(
                class_name=d["class_name"],
                entry_type=d["entry_type"],
                level=d["min_level"],
                name=d["name"],
                adept_pct=d["learned_pct"],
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
            return

        if evt.kind == "hunger":
            logger.info("Hunger warning level %s: %s", evt.data["severity"], evt.plain)
            return

        if evt.kind == "unknown":
            self.db.log_unknown_line(
                raw_ansi=evt.raw_ansi,
                plain_text=evt.plain,
                context_mode=self.parser.mode,
                room_vnum=room_vnum,
                in_combat=in_combat,
            )

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        addr = writer.get_extra_info("peername")
        logger.info("Mudlet connected from %s", addr)
        self.writer = writer

        try:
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
                    logger.warning("Malformed JSON from Mudlet: %s", line)
                    continue

                msg_type = msg.get("type")
                if msg_type == "hello":
                    enabled = bool(msg.get("enabled", False))
                    ks = bool(msg.get("kill_switch", False))
                    self.kill_switch_active = (not enabled) or ks
                    logger.info(
                        "Mudlet handshake: client=%s enabled=%s kill_switch=%s",
                        msg.get("client"),
                        enabled,
                        ks,
                    )
                    if not self.kill_switch_active:
                        self.start_autonomous_crawl_if_ready()
                elif msg_type == "control":
                    action = msg.get("action")
                    if action == "botstop":
                        self.engage_botstop(msg.get("reason", "mudlet_botstop"))
                    elif action == "botstart":
                        self.kill_switch_active = False
                        self.db.set_kv("kill_switch_active", False)
                        logger.info("Bot enabled via #botstart — starting/resuming crawlers & mapper.")
                        self.start_autonomous_crawl_if_ready()
                elif msg_type == "line":
                    raw_ansi = str(msg.get("raw_ansi", msg.get("plain", "")))
                    plain = str(msg.get("plain", ""))
                    is_prompt = bool(msg.get("is_prompt", False))
                    prompt_evt = self.parser.try_parse_prompt(plain or raw_ansi, raw_ansi)
                    effective_prompt = is_prompt or (prompt_evt is not None)

                    consumed = self.crawler.on_line(
                        raw_ansi, plain or raw_ansi, effective_prompt
                    )
                    if consumed:
                        self.db.log_raw_line(raw_ansi, plain, False, "crawler_capture")
                        continue

                    events = self.parser.feed_line(raw_ansi, is_prompt_hint=effective_prompt)
                    if not events:
                        self.db.log_raw_line(raw_ansi, plain, effective_prompt, "buffered")
                    for evt in events:
                        self.db.log_raw_line(raw_ansi, evt.plain, effective_prompt, evt.kind)
                        self.handle_parsed_event(evt)
        except Exception as exc:
            logger.exception("Client handler error: %s", exc)
        finally:
            self.engage_botstop("socket_disconnected")
            writer.close()
            await writer.wait_closed()
            self.writer = None
            logger.info("Mudlet disconnected from %s", addr)

    async def run(self) -> None:
        self._dispatcher_task = asyncio.create_task(self.dispatcher_loop())
        server = await asyncio.start_server(
            self.handle_client, self.config.host, self.config.port
        )
        addrs = ", ".join(str(s.getsockname()) for s in server.sockets)
        logger.info("DoD Python Brain listening on %s (DB: %s)", addrs, self.config.db_path)
        async with server:
            await server.serve_forever()


if __name__ == "__main__":
    cfg = BotConfig()
    brain = BotBrain(cfg)
    try:
        asyncio.run(brain.run())
    except KeyboardInterrupt:
        brain.db.close()
        logger.info("Shutdown complete.")
