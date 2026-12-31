"""Focused localhost-TCP automated tests for the two-phase transport architecture:
- Phase 1: Development-only direct Telnet research session (connection, RFC 854 IAC
  negotiation, credentialed login with secret/IP scrubbing, fragmented ANSI input,
  prompt handling, pager advance, unexpected disconnect + auto-reconnect, MasterCrawler
  HLIST archival & resume, controlled experiment persistence, synthetic provenance
  rejection, CommandGate enforcement, `#botstop`, and blocking autonomous gameplay by default, with a separately tested explicit CI-only opt-in).
- Phase 2: Explicit transition to Mudlet-only autonomous gameplay (closes Telnet,
  persists lock across restart, blocks direct Telnet commands/reconnects, prevents
  simultaneous transports, preserves exclusive Mudlet routing, and retains all Phase 1
  research data).

Uses an in-process localhost TCP mock Telnet server and isolated temp SQLite DBs;
these tests verify local code behavior and do NOT represent live tdod.org verification.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.dev_research import (
    DevTelnetResearchSession,
    ResearchTransportDisabledError,
    check_dev_research_readiness,
)
from dod_bot_pkg.telnet_client import DO, DONT, GA, IAC, OPT_ECHO, OPT_SGA, SB, SE, WILL, WONT

GAME_PROMPT = b"\x1b[32m[120/120hp 90/90mana 100/100mv Room: <#3001>]>\x1b[0m" + bytes((IAC, GA))


class _LocalMockMudServer:
    def __init__(self, *, expected_user: str = "testdev", expected_pass: str = "s3cr3tPass!", reject_password: bool = False) -> None:
        self.expected_user = expected_user
        self.expected_pass = expected_pass
        self.reject_password = reject_password
        self.server: Optional[asyncio.base_events.Server] = None
        self.port: int = 0
        self.connections: int = 0
        self.iac_received: list[tuple[int, int]] = []
        self.commands_received: list[str] = []
        self._active_writers: list[asyncio.StreamWriter] = []

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self.server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        for w in list(self._active_writers):
            try:
                w.close()
                await w.wait_closed()
            except Exception:
                pass
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    def force_drop_all(self) -> None:
        for w in list(self._active_writers):
            try:
                w.close()
            except Exception:
                pass

    def _strip_and_record_iac(self, data: bytes) -> bytes:
        out = bytearray()
        i = 0
        while i < len(data):
            if data[i] == IAC and i + 2 < len(data) and data[i + 1] in (WILL, WONT, DO, DONT):
                self.iac_received.append((data[i + 1], data[i + 2]))
                i += 3
                continue
            out.append(data[i])
            i += 1
        return bytes(out)

    async def _read_line(self, reader: asyncio.StreamReader) -> Optional[str]:
        buf = bytearray()
        while True:
            chunk = await reader.read(1024)
            if not chunk:
                return None
            clean = self._strip_and_record_iac(chunk)
            for b in clean:
                if b == 13:
                    continue
                if b == 10:
                    return buf.decode("utf-8", errors="replace")
                buf.append(b)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._active_writers.append(writer)
        try:
            # Telnet negotiation + subnegotiation + fragmented login prompt (no trailing newline)
            writer.write(bytes((IAC, WILL, OPT_SGA, IAC, WILL, OPT_ECHO, IAC, DO, 24, IAC, SB, 24, 1, IAC, SE)))
            writer.write(b"\x1b[1;31mWelcome to Dawn of Demise!\x1b[0m\r\n")
            writer.write(b"Enter your character's ")
            await writer.drain()
            await asyncio.sleep(0.02)
            writer.write(b"name or type NEW: " + bytes((IAC, GA)))
            await writer.drain()

            name = await self._read_line(reader)
            if name is None:
                return
            writer.write(bytes((IAC, WILL, OPT_ECHO)) + b"Password: " + bytes((IAC, GA)))
            await writer.drain()

            pw = await self._read_line(reader)
            if pw is None:
                return
            writer.write(bytes((IAC, WONT, OPT_ECHO)) + b"\r\n")
            if self.reject_password or name.strip().lower() != self.expected_user or pw != self.expected_pass:
                writer.write(b"Wrong password.\r\n")
                await writer.drain()
                return

            writer.write(b"Last connected from: 203.0.113.42\r\n")
            writer.write(b"Recent Changes: Stability updates.\r\n")
            writer.write(b"Press [ENTER]" + bytes((IAC, GA)))
            await writer.drain()

            _ = await self._read_line(reader)
            writer.write(b"Fading from reality into the Dawn of Demise...\r\n")
            writer.write(GAME_PROMPT)
            await writer.drain()

            while True:
                cmd = await self._read_line(reader)
                if cmd is None:
                    break
                c = cmd.strip()
                self.commands_received.append(c)
                clow = c.lower()
                if clow == "look":
                    # Deliberately fragment ANSI output across TCP chunks
                    writer.write(b"\x1b[1;33mTemple ")
                    await writer.drain()
                    await asyncio.sleep(0.02)
                    writer.write(b"Altar\x1b[0m\r\nA serene stone chamber.\r\n[Exits: north south]\r\n")
                    writer.write(GAME_PROMPT)
                elif clow == "where":
                    writer.write(b"You are in Town of Myrlith.\r\n")
                    writer.write(GAME_PROMPT)
                elif clow == "commands":
                    writer.write(b"look where recall help\r\n")
                    writer.write(GAME_PROMPT)
                elif clow.startswith("hlist"):
                    writer.write(
                        b"Help Topics in level range 0 to 100:\r\n"
                        b"  0 RECALL\r\n"
                        b"  0 MYRLITH\r\n"
                        b"2 pages found.\r\n"
                    )
                    writer.write(GAME_PROMPT)
                elif clow == "help recall":
                    writer.write(
                        b"\x1b[1;36mSyntax: recall\x1b[0m\r\n"
                        b"Returns you safely to Myrlith temple.\r\n"
                    )
                    writer.write(GAME_PROMPT)
                elif clow == "help myrlith":
                    writer.write(
                        b"Myrlith is the central starter city.\r\n"
                        b"Author: Builders\r\nLevels: 1-20\r\n"
                        b"[Press Enter to continue]\r\n"
                    )
                    await writer.drain()
                    _ = await self._read_line(reader)
                    writer.write(b"Recall brings travelers directly here.\r\n")
                    writer.write(GAME_PROMPT)
                elif clow == "quit":
                    writer.write(b"Alas, all good things must come to an end.\r\n")
                    await writer.drain()
                    break
                else:
                    writer.write(b"Huh?\r\n")
                    writer.write(GAME_PROMPT)
                await writer.drain()
        except Exception:
            pass
        finally:
            if writer in self._active_writers:
                self._active_writers.remove(writer)
            try:
                writer.close()
            except Exception:
                pass


class DevResearchAndPhaseTransitionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "research_test.db"
        self.profiles_path = self.root / "dod_profiles.json"
        self.creds_path = self.root / "dod_local_credentials.json"
        self.password = "s3cr3tPass!"
        self.profiles_path.write_text(
            json.dumps(
                {
                    "active_character": "testdev",
                    "credentials_file": "dod_local_credentials.json",
                    "trusted_players": [],
                    "profiles": {"testdev": {"name": "TestDev", "preferred_prompt_style": "bot"}},
                }
            ),
            encoding="utf-8",
        )
        self.creds_path.write_text(
            json.dumps(
                {
                    "characters": {
                        "testdev": {"account_or_name": "TestDev", "password": self.password}
                    }
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_brain(self, mud_port: int) -> BotBrain:
        cfg = BotConfig(
            db_path=str(self.db_path),
            profiles_path=str(self.profiles_path),
            credentials_path=str(self.creds_path),
            mud_host="127.0.0.1",
            mud_port=mud_port,
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg)
        brain.capture_idle_timeout = 1.5
        brain.capture_post_line_idle_timeout = 0.2
        return brain

    def test_full_phase1_research_reconnect_crawl_experiment_and_phase2_lockout(self) -> None:
        async def scenario() -> None:
            server = _LocalMockMudServer(expected_user="testdev", expected_pass=self.password)
            await server.start()
            brain = self._make_brain(server.port)
            try:
                # Readiness passes with real non-placeholder profile + credentials (no password leaked)
                ready = check_dev_research_readiness(brain, env={})
                self.assertTrue(ready["ready"])
                self.assertNotIn(self.password, json.dumps(ready))

                session = DevTelnetResearchSession(
                    brain,
                    auto_reconnect=True,
                    backoff_scale=0.02,
                    login_timeout_sec=5.0,
                    prompt_flush_delay_sec=0.03,
                    fallback_flush_delay_sec=0.08,
                )
                auth = await session.connect_and_authenticate()
                self.assertTrue(auth["authenticated"], f"Auth failed: {auth}")
                self.assertEqual(brain.runtime_phase, "dev_research")
                self.assertEqual(brain.active_transport_mode(), "dev_telnet_research")
                self.assertEqual(brain.get_diagnostics()["connection_mode"], "mudlet")

                # Telnet IAC negotiation verified (DO SGA, DO ECHO, WONT TTYPE)
                self.assertIn((DO, OPT_SGA), server.iac_received)
                self.assertIn((DO, OPT_ECHO), server.iac_received)
                self.assertIn((WONT, 24), server.iac_received)
                self.assertIn((DONT, OPT_ECHO), server.iac_received)

                # Autonomous gameplay loop MUST NOT start over direct Telnet
                brain.start_autonomous_if_ready()
                self.assertFalse(brain.orchestrator.running)

                # Fragmented ANSI command routed through CommandGate -> BotBrain -> SQLite
                look_res = await session.send_research_command("look")
                self.assertTrue(any("Temple Altar" in l for l in look_res["plain_lines"]))
                self.assertEqual(look_res["provenance"], "live_observation")

                # Explicit safe inspections bypass only the redundant-query heuristic;
                # normal cooldowns and repeat limits remain active.
                gate_calls: list[tuple[str, dict[str, Any]]] = []

                class _GateResult:
                    outcome = "ok"
                    lines = ["It is raining in the valley."]

                original_gate_send = brain.gate.send

                async def _capture_gate_send(command: str, **kwargs: Any) -> _GateResult:
                    gate_calls.append((command, kwargs))
                    return _GateResult()

                brain.gate.send = _capture_gate_send
                try:
                    weather_res = await session.send_research_command(
                        "weather",
                        record_world_response=False,
                    )
                finally:
                    brain.gate.send = original_gate_send
                self.assertEqual(weather_res["outcome"], "ok")
                self.assertEqual(gate_calls[0][1].get("log_as"), "weather")

                # Verify password and 'Last connected from:' IP are scrubbed from DB logs
                raw_rows = brain.db.conn.execute("SELECT raw_ansi, plain_text FROM raw_logs").fetchall()
                joined_raw = "\n".join(f"{r['raw_ansi']} {r['plain_text']}" for r in raw_rows)
                self.assertNotIn(self.password, joined_raw)
                self.assertNotIn("203.0.113.42", joined_raw)
                cmd_rows = brain.db.conn.execute("SELECT command FROM command_log").fetchall()
                cmd_text = "\n".join(str(r["command"]) for r in cmd_rows)
                self.assertNotIn(self.password, cmd_text)
                self.assertIn("look", cmd_text)

                # Full HLIST refresh must archive the old repository copy and
                # replace it with a fresh live server capture (including raw ANSI).
                brain.db.upsert_help_topic(
                    primary_keyword="RECALL",
                    min_level=0,
                    aliases=["RECALL"],
                    keywords_raw="RECALL",
                    body_raw_ansi="STALE REPOSITORY COPY",
                    body_plain="STALE REPOSITORY COPY",
                )
                hrep = await session.run_hlist_crawl(refresh_hlist=True)
                self.assertTrue(hrep["is_complete"])
                self.assertEqual(hrep["expected_total"], 2)
                self.assertEqual(hrep["acquired_count"], 2)
                self.assertIn("help recall", [cmd.lower() for cmd in server.commands_received])
                arch_recall = brain.db.get_help_archive_entries("RECALL")
                self.assertGreaterEqual(len(arch_recall), 2)
                self.assertTrue(any("STALE REPOSITORY COPY" in e["body_plain"] for e in arch_recall))
                self.assertTrue(any("\x1b[1;36mSyntax: recall\x1b[0m" in e["body_raw_ansi"] for e in arch_recall))
                arch_myrlith = brain.db.get_help_archive_entries("MYRLITH")
                self.assertTrue(any("Recall brings travelers directly here." in e["body_plain"] for e in arch_myrlith))

                # Controlled live experiment persistence & synthetic provenance rejection
                with self.assertRaises(ValueError):
                    await session.run_experiment(
                        title="Bad",
                        hypothesis="Should reject simulated provenance",
                        commands=["where"],
                        provenance="simulated",
                    )
                exp = await session.run_experiment(
                    title="Verify starter area command",
                    hypothesis="`where` reports Town of Myrlith from room 3001",
                    commands=["where"],
                    variables={"room_vnum": 3001},
                    evaluator=lambda obs: {
                        "result_summary": "Confirmed Town of Myrlith",
                        "provenance": "verified_mechanic",
                        "confidence": 1.0,
                        "validated_discoveries": [
                            {"entity_type": "area", "entity_name": "Town of Myrlith", "field_name": "verified_start", "value": True}
                        ],
                    },
                )
                self.assertEqual(exp["status"], "completed")
                self.assertEqual(exp["provenance"], "verified_mechanic")

                # Same research session must reconnect even while the autonomous
                # orchestrator is active; unrelated/new transports remain forbidden.
                brain.orchestrator.start("test_reconnect_in_progress")
                prev_conns = server.connections
                server.force_drop_all()
                await asyncio.sleep(0.05)
                reconnected = await session.wait_for_reconnect(timeout_sec=5.0)
                self.assertTrue(reconnected)
                self.assertGreater(server.connections, prev_conns)
                self.assertGreaterEqual(session.reconnect_count, 1)
                self.assertEqual(brain.active_transport_mode(), "dev_telnet_research")
                brain.orchestrator.stop("test_reconnect_complete", kill_switch=False)

                # `#botstop` blocks research commands via CommandGate enforcement
                brain.engage_botstop("test_safety_stop")
                with self.assertRaises(FailedActionError):
                    await session.send_research_command("where")
                brain.kill_switch_active = False
                brain._user_botstop_tripped = False

                # PHASE 2: Explicit transition to Mudlet-only autonomous gameplay
                cmd_count_before = len(server.commands_received)
                transition = await session.transition_to_mudlet_gameplay(reason="ready_for_mudlet")
                self.assertTrue(transition["telnet_disconnected"])
                self.assertTrue(transition["mudlet_exclusive"])
                self.assertEqual(brain.runtime_phase, "mudlet_gameplay")
                self.assertTrue(brain.is_mudlet_gameplay_locked())
                self.assertFalse(session.is_connected)
                self.assertEqual(brain.active_transport_mode(), "none")
                self.assertEqual(transition["retained"]["help_topics_with_body"], 2)
                self.assertEqual(transition["retained"]["research_experiments"], 1)

                # Direct Telnet MUST NOT issue commands after Phase 2 activation
                with self.assertRaises(ResearchTransportDisabledError):
                    await session.send_research_command("look")
                with self.assertRaises(ResearchTransportDisabledError):
                    await session.connect_and_authenticate()
                with self.assertRaises(ConnectionError):
                    await brain._send_transport_command("look")
                self.assertEqual(len(server.commands_received), cmd_count_before)

                # Mudlet bridge routing still works exclusively in Phase 2
                brain._http_session_active = True
                brain._http_heartbeat_seen = True
                brain._http_last_seen = brain._clock()
                self.assertEqual(brain.active_transport_mode(), "http")
                await brain._send_transport_command("look")
                queued = brain._drain_http_outbound()
                self.assertTrue(any(p.get("cmd") == "look" for p in queued))
                self.assertEqual(len(server.commands_received), cmd_count_before)

                # Cannot reset back to dev research while Mudlet bridge is connected
                with self.assertRaises(RuntimeError):
                    brain.reset_for_dev_research(confirm="ENABLE_DEV_RESEARCH_ONLY")
            finally:
                brain.db.conn.close()
                await server.stop()

            # Lock & all Phase 1 research knowledge persist across BotBrain restart
            reopened = self._make_brain(server.port)
            try:
                self.assertTrue(reopened.is_mudlet_gameplay_locked())
                self.assertEqual(reopened.get_diagnostics()["mudlet_gameplay_locked"], True)
                self.assertEqual(check_dev_research_readiness(reopened, env={})["reason"], "disabled_by_gameplay_mode")
                reopened_recall = reopened.db.get_help_archive_entries("RECALL")
                # Both the stale repository snapshot and the refreshed live
                # server body are intentionally retained across restart.
                self.assertGreaterEqual(len(reopened_recall), 2)
                self.assertTrue(any("STALE REPOSITORY COPY" in e["body_plain"] for e in reopened_recall))
                self.assertTrue(any("\\x1b[1;36mSyntax: recall\\x1b[0m" in e["body_raw_ansi"] for e in reopened_recall))
                self.assertEqual(len(reopened.db.list_research_experiments()), 1)
                eff = reopened.world_intel.get_effective_fact("area", "Town of Myrlith", "verified_start")
                self.assertEqual(eff["effective_value"], True)
                self.assertEqual(eff["effective_provenance"], "verified_mechanic")
            finally:
                reopened.db.conn.close()

        asyncio.run(scenario())


    def test_explicit_ci_telnet_autonomous_opt_in_starts_orchestrator(self) -> None:
        async def scenario() -> None:
            class ConnectedTestTransport:
                def is_connected(self) -> bool:
                    return True

            brain = BotBrain(
                BotConfig(
                    db_path=str(self.db_path),
                    profiles_path=str(self.profiles_path),
                    credentials_path=str(self.creds_path),
                    mud_host="127.0.0.1",
                    mud_port=4000,
                ),
                allow_dev_telnet_autonomous_test=True,
            )
            try:
                brain.db.update_character_vitals(char_name="TestDev", level=2, class_name="Angel")
                brain.login.state = type(brain.login.state).LOGGED_IN
                brain.kill_switch_active = False
                brain.attach_dev_research_telnet(ConnectedTestTransport())

                async def start_only() -> None:
                    brain.orchestrator.start("explicit_ci_test")

                brain._startup_sequence = start_only  # type: ignore[method-assign]
                brain.start_autonomous_if_ready()
                self.assertIsNotNone(brain._startup_task)
                await brain._startup_task
                self.assertTrue(brain.orchestrator.running)
                self.assertEqual(brain.current_operating_mode(), "dev_telnet_autonomous_test")
                brain.orchestrator.stop("test_complete", kill_switch=True)
            finally:
                brain.db.close()

        asyncio.run(scenario())

    def test_missing_credentials_and_auth_failure_reported_precisely(self) -> None:
        self.creds_path.unlink()
        brain = self._make_brain(4000)
        try:
            ready = check_dev_research_readiness(brain, env={})
            self.assertFalse(ready["ready"])
            self.assertEqual(ready["reason"], "missing_credentials")
            self.assertEqual(ready["character_name"], "TestDev")
            self.assertFalse(ready["has_credentials"])
        finally:
            brain.db.conn.close()

    def test_wrong_password_halts_cleanly_as_auth_failed(self) -> None:
        async def scenario() -> None:
            server = _LocalMockMudServer(reject_password=True)
            await server.start()
            brain = self._make_brain(server.port)
            try:
                session = DevTelnetResearchSession(brain, auto_reconnect=False, login_timeout_sec=4.0)
                auth = await session.connect_and_authenticate()
                self.assertFalse(auth["authenticated"])
                self.assertEqual(auth["status"], "auth_failed")
                self.assertIn("Wrong password", str(auth["error"]))
                self.assertNotIn(self.password, str(auth))
                self.assertEqual(brain.active_transport_mode(), "none")
            finally:
                brain.db.conn.close()
                await server.stop()

        asyncio.run(scenario())

    def test_simultaneous_mudlet_blocks_dev_telnet_attachment(self) -> None:
        brain = self._make_brain(4000)
        try:
            brain._http_session_active = True
            brain._http_heartbeat_seen = True
            brain._http_last_seen = brain._clock()
            ready = check_dev_research_readiness(brain, env={})
            self.assertFalse(ready["ready"])
            self.assertEqual(ready["reason"], "mudlet_bridge_active:http")
            with self.assertRaises(RuntimeError):
                brain.attach_dev_research_telnet(object())
        finally:
            brain.db.conn.close()


if __name__ == "__main__":
    unittest.main()
