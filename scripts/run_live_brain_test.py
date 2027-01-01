#!/usr/bin/env python3
"""Run a controlled live BotBrain/Telnet diagnostic and write a secret-free report.

Authentication is optional for the first network preflight. For authenticated
inspection, configure DOD_RESEARCH_CHAR_NAME and DOD_RESEARCH_CHAR_PASSWORD as
GitHub Actions secrets. No credentials are written to the report or artifact.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import traceback
import sys
from pathlib import Path

# Ensure repository-root packages resolve when invoked as a script from scripts/.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from typing import Any

from dod_bot_pkg.config import (
    ActiveCharacterSession,
    BotConfig,
    CharacterCredentials,
    CharacterProfile,
)
from dod_bot_pkg.dev_research import (
    DevTelnetResearchSession,
    check_dev_research_readiness,
    probe_tcp_endpoint,
)
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.mapper import parse_where_area
from scripts.build_master_db import build_master_database


def _safe_progress_count(db: Any, table: str) -> int:
    """Return a small telemetry count without making a missing optional table fatal."""
    try:
        exists = db.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if not exists:
            return 0
        return int(db.conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    except Exception:
        return 0


async def monitor_until_target_level(
    brain: Any,
    orchestrator: Any,
    *,
    target_level: int = 5,
    max_seconds: float = 14_400.0,
    max_idle_seconds: float = 900.0,
    poll_interval: float = 5.0,
    snapshot_interval: float = 30.0,
    clock: Any = time.monotonic,
    sleep: Any = asyncio.sleep,
) -> dict[str, Any]:
    """Monitor BotBrain-owned gameplay until level target, inactivity, or hard cap.

    The monitor never sends gameplay commands itself. The production
    orchestrator remains the sole controller of the authenticated MUD session.
    """
    target_level = max(1, int(target_level))
    max_seconds = max(0.0, float(max_seconds))
    max_idle_seconds = max(0.0, float(max_idle_seconds))
    poll_interval = max(0.25, float(poll_interval))
    snapshot_interval = max(poll_interval, float(snapshot_interval))
    started = float(clock())
    last_activity_at = started
    last_snapshot_at = started - snapshot_interval
    snapshots: list[dict[str, Any]] = []
    stop_reason = "unknown"

    def capture() -> tuple[dict[str, Any], dict[str, Any]]:
        state = brain.db.get_character_state()
        telemetry = {
            "command_log_count": _safe_progress_count(brain.db, "command_log"),
            "decision_trace_count": _safe_progress_count(brain.db, "decision_traces"),
            "combat_log_count": _safe_progress_count(brain.db, "combat_logs"),
            "level_up_events": _safe_progress_count(brain.db, "level_up_events"),
        }
        return state, telemetry

    state, telemetry = capture()
    last_activity_signature = (
        int(state.get("level") or 0),
        state.get("xp_cur"),
        state.get("room_title") or state.get("room_vnum"),
        telemetry["combat_log_count"],
        telemetry["level_up_events"],
    )

    def record_snapshot(elapsed: float, current: dict[str, Any], metrics: dict[str, Any]) -> None:
        nonlocal last_snapshot_at
        snap = {
            "elapsed_seconds": round(elapsed, 1),
            "level": int(current.get("level") or 0),
            "xp_cur": current.get("xp_cur"),
            "room": current.get("room_title") or current.get("room_vnum"),
            "room_vnum": current.get("room_vnum"),
            "task": str(getattr(orchestrator, "current_task", "")),
            "reason": str(getattr(orchestrator, "current_reason", "")),
            "paused_stuck": bool(getattr(orchestrator, "paused_stuck", False)),
            **metrics,
        }
        snapshots.append(snap)
        last_snapshot_at = elapsed
        print(
            "LIVE_PROGRESS: "
            f"elapsed={elapsed:.0f}s level={snap['level']} xp={snap['xp_cur']} "
            f"room={snap['room']} task={snap['task']} "
            f"commands={snap['command_log_count']} kills={snap['combat_log_count']}",
            flush=True,
        )

    record_snapshot(0.0, state, telemetry)
    reached = int(state.get("level") or 0) >= target_level
    if reached:
        stop_reason = "target_level_already_reached"
    else:
        while bool(getattr(orchestrator, "running", False)):
            elapsed = max(0.0, float(clock()) - started)
            remaining = max_seconds - elapsed
            if remaining <= 0:
                stop_reason = "maximum_duration_reached"
                break
            idle_for = max(0.0, float(clock()) - last_activity_at)
            if idle_for >= max_idle_seconds:
                stop_reason = "no_autonomous_activity_timeout"
                break
            await sleep(min(poll_interval, remaining, max(0.25, max_idle_seconds - idle_for)))
            state, telemetry = capture()
            elapsed = max(0.0, float(clock()) - started)
            level = int(state.get("level") or 0)
            activity_signature = (
                level,
                state.get("xp_cur"),
                state.get("room_title") or state.get("room_vnum"),
                telemetry["combat_log_count"],
                telemetry["level_up_events"],
            )
            activity_changed = activity_signature != last_activity_signature
            if activity_changed:
                last_activity_signature = activity_signature
                last_activity_at = float(clock())
            # Record meaningful changes immediately and unchanged state on a
            # periodic cadence so an idle loop remains visible in the artifact.
            if activity_changed or elapsed - last_snapshot_at >= snapshot_interval:
                record_snapshot(elapsed, state, telemetry)
            reached = level >= target_level
            if reached:
                stop_reason = "target_level_reached"
                break
            if not bool(getattr(orchestrator, "running", False)):
                stop_reason = "orchestrator_stopped_before_target"
                break
        else:
            stop_reason = "orchestrator_stopped_before_target"

    final_state, final_telemetry = capture()
    elapsed = max(0.0, float(clock()) - started)
    reached = int(final_state.get("level") or 0) >= target_level
    if reached:
        stop_reason = "target_level_reached"
    result = {
        "target_level": target_level,
        "target_reached": reached,
        "stop_reason": stop_reason,
        "elapsed_seconds": round(elapsed, 1),
        "max_seconds": max_seconds,
        "max_idle_seconds": max_idle_seconds,
        "poll_interval_seconds": poll_interval,
        "orchestrator_running_at_end": bool(getattr(orchestrator, "running", False)),
        "paused_stuck_at_end": bool(getattr(orchestrator, "paused_stuck", False)),
        "final_state": final_state,
        "final_telemetry": final_telemetry,
        "snapshots": snapshots,
    }
    print(
        "LIVE_PROGRESS: "
        f"target_level={target_level} reached={reached} "
        f"stop_reason={stop_reason} final_level={final_state.get('level')} "
        f"elapsed={elapsed:.0f}s",
        flush=True,
    )
    return result


def evaluate_level5_acceptance(
    *,
    target_level_verified: bool,
    return_to_avatar_step: dict[str, Any] | None,
    equipped_gear: list[dict[str, Any]],
    commands: list[dict[str, Any]],
    kill_count_delta: int,
    kill_xp_delta: int,
) -> dict[str, Any]:
    """Require weapon, SW/SW return to #1716, up/west route, kill and XP."""
    rows = [
        {
            "index": i,
            "command": str(row.get("command") or "").strip().lower(),
            "response": str(row.get("response_excerpt") or "").lower(),
        }
        for i, row in enumerate(commands)
    ]

    def find_after(start: int, predicate: Any) -> int | None:
        return next((int(row["index"]) for row in rows if row["index"] > start and predicate(row)), None)

    request_idx = next(
        (row["index"] for row in rows if row["command"] in ("say i need a weapon", 'say "i need a weapon"')),
        None,
    )
    wield_idx = find_after(request_idx, lambda row: row["command"].startswith("wield ")) if request_idx is not None else None
    southwest_indices = [
        row["index"] for row in rows
        if wield_idx is not None and row["index"] > wield_idx and row["command"] in ("southwest", "sw")
    ]
    return_step = return_to_avatar_step or {}
    try:
        return_detail = json.loads(return_step.get("detail_json") or "{}")
    except Exception:
        return_detail = {}
    return_title = str(return_detail.get("title") or "").lower()
    return_path = [str(x).strip().lower() for x in (return_detail.get("path") or [])]
    hideout_confirmed = (
        str(return_step.get("status") or "").lower() == "done"
        and (
            bool(return_detail.get("avatar_confirmed"))
            or int(return_detail.get("room_vnum") or 0) == 1716
            or "underground hideout" in return_title
        )
        and len([x for x in return_path if x in ("southwest", "sw")]) >= 2
        and len(southwest_indices) >= 2
    )
    last_southwest = southwest_indices[-1] if len(southwest_indices) >= 2 else -1
    up_idx = find_after(last_southwest, lambda row: row["command"] in ("up", "u"))
    west_idx = find_after(up_idx, lambda row: row["command"] in ("west", "w")) if up_idx is not None else None
    consider_idx = find_after(west_idx, lambda row: row["command"].startswith("consider ")) if west_idx is not None else None
    kill_idx = find_after(west_idx, lambda row: row["command"].startswith("kill ")) if west_idx is not None else None
    up_response = rows[up_idx]["response"] if up_idx is not None else ""
    west_response = rows[west_idx]["response"] if west_idx is not None else ""
    tunnel_ok = "hidden tunnel" in up_response or "1713" in up_response
    courtyard_ok = "southeast outer courtyard" in west_response or "1605" in west_response
    slots = {str(x.get("slot") or "").strip().lower() for x in equipped_gear}
    weapon_wielded = bool(slots & {"wield", "wielded", "main_hand", "weapon", "dual_wield"})
    armor_slots = sorted(
        slot for slot in slots
        if slot not in {"wield", "wielded", "main_hand", "weapon", "dual_wield", "light"}
    )
    checks = {
        "weapon_request_seen": request_idx is not None,
        "weapon_wield_command_after_request": wield_idx is not None,
        "weapon_verified_in_wield_slot": weapon_wielded,
        "starter_armor_verified": len(armor_slots) >= 2,
        "southwest_southwest_return_to_hideout_1716": hideout_confirmed,
        "up_to_hidden_tunnel_1713": up_idx is not None and tunnel_ok,
        "west_to_southeast_courtyard_1605": west_idx is not None and courtyard_ok,
        "mob_considered_after_route": consider_idx is not None,
        "kill_after_route": kill_idx is not None and int(kill_count_delta) > 0,
        "positive_kill_xp": int(kill_xp_delta) > 0,
        "server_score_confirms_level_5": bool(target_level_verified),
    }
    failed = [name for name, passed in checks.items() if not passed]
    return {
        "passed": not failed,
        "checks": checks,
        "failed_checks": failed,
        "route_command_indices": {
            "weapon_request": request_idx,
            "wield": wield_idx,
            "southwest_moves": southwest_indices,
            "hideout_up": up_idx,
            "west": west_idx,
            "consider": consider_idx,
            "kill": kill_idx,
        },
        "return_to_avatar": {
            "status": return_step.get("status"),
            "title": return_title,
            "room_vnum": return_detail.get("room_vnum"),
            "path": return_path,
        },
        "equipped_slots": sorted(slots),
        "armor_slots": armor_slots,
        "kill_count_delta": int(kill_count_delta),
        "kill_xp_delta": int(kill_xp_delta),
    }


async def run(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Build the same complete, verified master DB that Squishums is intended
    # to consume, rather than testing against an empty or partial CI database.
    master_db_build = build_master_database(
        output_path=db_path,
        root_dir=Path(__file__).resolve().parents[1],
        backup_existing=False,
    )
    cfg = BotConfig(
        db_path=str(db_path),
        profiles_path=args.profiles,
        credentials_path=args.credentials,
        env_file=args.env_file,
    )
    brain = BotBrain(
        cfg,
        require_existing_db=True,
        verify_db_integrity=True,
        require_populated_knowledge=True,
        allow_dev_telnet_autonomous_test=True,
    )
    # BotBrain's normal startup loader intentionally reads local profiles/.env.
    # The CI runner receives its research credentials as process environment
    # variables, so explicitly bind that one authorized research identity here.
    research_name = str(os.environ.get("DOD_RESEARCH_CHAR_NAME") or "").strip()
    research_password = str(os.environ.get("DOD_RESEARCH_CHAR_PASSWORD") or "")
    if research_name and research_password:
        prior_trusted = getattr(brain.session, "trusted_players", frozenset())
        brain.session = ActiveCharacterSession(
            profile=CharacterProfile(
                profile_id="live_test_research",
                name=research_name,
            ),
            credentials=CharacterCredentials(
                account_or_name=research_name,
                password=research_password,
            ),
            trusted_players=frozenset(prior_trusted),
        )
        # This runner always uses an isolated CI database, never a user's
        # private populated database.
        brain.db.update_character_vitals(char_name=research_name)

    send_times: list[float] = []
    send_lock = asyncio.Lock()
    original_send = brain.gate.send

    async def paced_gate_send(*call_args: Any, **call_kwargs: Any) -> Any:
        # Serialize ALL CommandGate traffic so concurrent startup/orchestrator
        # tasks cannot race the two-second minimum interval.
        async with send_lock:
            now = time.monotonic()
            if send_times:
                wait = 2.0 - (now - send_times[-1])
                if wait > 0:
                    await asyncio.sleep(wait)
            send_times.append(time.monotonic())
            return await original_send(*call_args, **call_kwargs)

    brain.gate.send = paced_gate_send
    report: dict[str, Any] = {
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target": "tdod.org:4000",
        "runner": "GitHub Actions",
        "brain_loaded": True,
        "master_db_build": master_db_build,
        "transport": "repository DevTelnetResearchSession + TelnetLineClient",
        "command_path": "BotBrain CommandGate",
        "minimum_command_interval_seconds": 2.0,
        "credentials_present": bool(
            os.environ.get("DOD_RESEARCH_CHAR_NAME")
            and os.environ.get("DOD_RESEARCH_CHAR_PASSWORD")
        ),
        "commands_sent": 0,
        "command_intervals_seconds": [],
    }
    session: DevTelnetResearchSession | None = None
    try:
        # Load repository-derived empirical, Cartobot, egg, and full slist
        # knowledge into the same isolated database before live observations.
        # This is the actual reference corpus the decision systems will query.
        report["repository_knowledge_assimilation"] = brain.assimilate_repository_knowledge()
        report["knowledge_readiness_before_live"] = brain.inspect_persistent_knowledge()
        tcp = await probe_tcp_endpoint(args.host, args.port, timeout_sec=args.connect_timeout)
        report["tcp_probe"] = tcp
        readiness = check_dev_research_readiness(brain, env=os.environ)
        report["readiness"] = {
            "ready": bool(readiness.get("ready")),
            "reason": readiness.get("reason"),
            "character_name": readiness.get("character_name"),
            "has_credentials": bool(readiness.get("has_credentials")),
            "mudlet_gameplay_locked": bool(readiness.get("mudlet_gameplay_locked")),
        }
        if not tcp.get("reachable"):
            report["status"] = "network_unreachable"
            report["error"] = tcp.get("error")
            return report
        if not readiness.get("ready"):
            report["status"] = "tcp_reachable_credentials_or_profile_required"
            report["authenticated"] = False
            return report

        session = DevTelnetResearchSession(
            brain,
            host=args.host,
            port=args.port,
            auto_reconnect=True,
            connect_timeout_sec=args.connect_timeout,
            login_timeout_sec=args.login_timeout,
        )
        auth = await session.connect_and_authenticate(login_timeout_sec=args.login_timeout)
        report["authenticated"] = bool(auth.get("authenticated"))
        report["login_status"] = auth.get("status")
        report["session_id"] = auth.get("session_id")
        if not auth.get("authenticated"):
            report["status"] = "authentication_failed"
            report["error"] = auth.get("error")
            return report

        # Read-only commands only: no movement, combat, purchases, or character changes.
        inspection = await session.inspect_world(
            commands=("score", "look", "where", "exits", "inventory", "equipment"),
            index_after=False,
        )
        report["inspection"] = [
            {
                "command": item.get("command"),
                "outcome": item.get("outcome"),
                "error": item.get("error"),
                "provenance": item.get("provenance"),
                "plain_lines": list(item.get("plain_lines") or [])[:60],
            }
            for item in inspection.get("results", [])
        ]
        report["character_state"] = {
            key: brain.db.get_character_state().get(key)
            for key in (
                "char_name", "level", "class_name", "race", "hp_cur", "hp_max",
                "mv_cur", "mv_max", "room_vnum", "room_title", "room_area",
            )
        }
        where_result = next(
            (item for item in inspection.get("results", []) if item.get("command") == "where"),
            {},
        )
        observed_area = parse_where_area(list(where_result.get("plain_lines") or []), brain.db) or "Unknown Area"
        look_result = next(
            (item for item in inspection.get("results", []) if item.get("command") == "look"),
            {},
        )
        observed_look_lines = list(look_result.get("plain_lines") or [])
        room_key = await brain.mapper.sync_current_room(
            current_area=observed_area,
            observed_lines=observed_look_lines,
        )
        # Some live prompt/ANSI variants omit a parseable room VNUM even
        # though the LOOK text unambiguously names one of the four Academy
        # rooms. Preserve that verified room identity so fresh-character
        # bootstrap is not silently disabled by a null map key/VNUM.
        look_text_low = "\n".join(str(line) for line in observed_look_lines).lower()
        academy_title = None
        if "avatar of hilorex" in look_text_low:
            academy_title = "Avatar of Hilorex"
        elif "plain underground room" in look_text_low and "smithy" in look_text_low:
            academy_title = "Plain Underground Room, before the Smithy"
        elif "hilorex's smithy" in look_text_low or "cyclopean blacksmith" in look_text_low:
            academy_title = "Hilorex's Smithy"
        elif "magical room" in look_text_low:
            academy_title = "Magical Room"
        room_mapping_fallback = None
        if academy_title:
            state_now = brain.db.get_character_state()
            if not str(state_now.get("room_title") or "").strip() or str(state_now.get("room_title") or "").strip().lower() == "unknown":
                brain.db.update_character_vitals(
                    room_title=academy_title,
                    room_area="Academy of Hilorex",
                )
                room_mapping_fallback = {
                    "applied": True,
                    "room_title": academy_title,
                    "room_area": "Academy of Hilorex",
                    "room_vnum_preserved": state_now.get("room_vnum"),
                }
            else:
                room_mapping_fallback = {
                    "applied": False,
                    "reason": "existing_room_title_preserved",
                    "room_title": state_now.get("room_title"),
                }
        report["room_mapping_fallback"] = room_mapping_fallback
        report["room_mapping"] = {
            "room_key": room_key,
            "area_from_where": observed_area,
            "character_state_after_mapping": {
                key: brain.db.get_character_state().get(key)
                for key in ("room_vnum", "room_title", "room_area", "room_key")
            },
            "room_record": brain.db.get_room(room_key) if room_key else None,
        }
        report["character_state"] = {
            key: brain.db.get_character_state().get(key)
            for key in (
                "char_name", "level", "class_name", "race", "hp_cur", "hp_max",
                "mv_cur", "mv_max", "room_vnum", "room_title", "room_area",
            )
        }
        # Live character progression has priority over bulk help ingestion.
        # Do not spend the authenticated game session crawling hundreds of
        # help entries before BotBrain can move, gear, and level the character.
        print("LIVE_TEST: authenticated inspection complete; starting BotBrain before HLIST crawl", flush=True)
        # Snapshot the exact first decision and its attached knowledge context
        # before starting the loop, so the report proves what guidance the
        # planner had available when choosing training/equipment/leveling.
        first_plan = brain.planner.plan_next_task(brain.db.get_character_state())
        report["pre_autonomy_plan"] = {
            "task_type": first_plan.task_type,
            "category": first_plan.category,
            "reason": first_plan.reason,
            "target": first_plan.target,
            "metadata": first_plan.metadata,
        }

        # Continue on the SAME authenticated socket: enable the explicitly
        # test-only autonomous path, run BotBrain's normal startup sequence,
        # then let the production orchestrator plan and execute a sustained batch.
        report["pre_autonomy_state"] = brain.db.get_character_state()
        print("LIVE_TEST: starting BotBrain autonomous gameplay now", flush=True)
        brain.start_autonomous_if_ready()
        startup_task = getattr(brain, "_startup_task", None)
        if startup_task is not None:
            await asyncio.wait_for(asyncio.shield(startup_task), timeout=args.startup_timeout)
        orch = brain.orchestrator
        report["autonomous_start"] = {
            "running": bool(orch.running),
            "task": str(orch.current_task),
            "reason": str(orch.current_reason),
            "paused_stuck": bool(orch.paused_stuck),
            "mode": brain.current_operating_mode(),
            "transport": brain.active_transport_mode(),
        }
        report["autonomous_baseline"] = {
            "command_log_count": int(brain.db.conn.execute("SELECT COUNT(*) FROM command_log").fetchone()[0]),
            "command_log_max_id": int(brain.db.conn.execute("SELECT COALESCE(MAX(id), 0) FROM command_log").fetchone()[0]),
            "decision_trace_count": int(brain.db.conn.execute("SELECT COUNT(*) FROM decision_traces").fetchone()[0]),
            "kill_history_count": int(brain.db.conn.execute("SELECT COUNT(*) FROM kill_history").fetchone()[0]),
            "kill_history_xp": int(brain.db.conn.execute("SELECT COALESCE(SUM(xp_gained), 0) FROM kill_history").fetchone()[0]),
            "character_state": brain.db.get_character_state(),
            "equipped_gear": brain.db.get_equipped_gear(),
        }
        if orch.running:
            report["autonomous_window_seconds"] = args.max_level_seconds
            report["level_progression"] = await monitor_until_target_level(
                brain,
                orch,
                target_level=args.target_level,
                max_seconds=args.max_level_seconds,
                max_idle_seconds=args.max_idle_seconds,
            )
        else:
            report["level_progression"] = {
                "target_level": args.target_level,
                "target_reached": False,
                "stop_reason": "autonomous_start_blocked",
                "elapsed_seconds": 0.0,
                "final_state": brain.db.get_character_state(),
                "final_telemetry": {},
                "snapshots": [],
            }

        # Do not accept a prompt-derived level transition alone. Refresh SCORE
        # on the same authenticated socket and require that independent server
        # response to confirm the requested level.
        score_ok = False
        score_updates = None
        authoritative_state = brain.db.get_character_state()
        level_target_verified = False
        # The autonomous loop and the validation SCORE query must never
        # compete for the same authenticated Telnet socket. Stop/cancel the
        # BotBrain loop without engaging the global kill switch before asking
        # the server to independently confirm the target level.
        report["orchestrator_stopped_after_target"] = False
        if report["level_progression"].get("target_reached"):
            loop_task = getattr(orch, "_loop_task", None)
            orch.stop("level_target_observed_before_score_refresh", kill_switch=False)
            report["orchestrator_stopped_after_target"] = True
            if loop_task is not None and not loop_task.done():
                try:
                    await asyncio.wait_for(
                        asyncio.gather(loop_task, return_exceptions=True),
                        timeout=5.0,
                    )
                except Exception:
                    pass
            score_ok, score_updates = await brain._inspect_score_step()
            authoritative_state = brain.db.get_character_state()
            level_target_verified = bool(
                score_ok and int(authoritative_state.get("level") or 0) >= int(args.target_level)
            )
        report["level_progression"]["score_refresh_ok"] = bool(score_ok)
        report["level_progression"]["score_updates"] = score_updates
        report["level_progression"]["authoritative_state"] = authoritative_state
        report["level_progression"]["target_level_verified"] = level_target_verified

        report["autonomous_end"] = {
            "running": bool(orch.running),
            "task": str(orch.current_task),
            "reason": str(orch.current_reason),
            "paused_stuck": bool(orch.paused_stuck),
            "panel_alert": str(orch.panel_alert or ""),
            "supervisor": orch.supervisor.status_fields() if orch.supervisor is not None else {},
            "transport_connected": bool(session.is_connected),
            "authenticated": bool(session.is_authenticated),
            "disconnect_count": int(session.disconnect_count),
            "reconnect_count": int(session.reconnect_count),
        }
        report["decision_history"] = list(orch.decision_history)[-100:]
        report["post_autonomy_state"] = brain.db.get_character_state()
        report["equipped_gear_after_autonomy"] = brain.db.get_equipped_gear()

        print(
            "LIVE_TEST: autonomous gameplay finished; "
            f"level={report['post_autonomy_state'].get('level')} "
            f"room={report['post_autonomy_state'].get('room_vnum')} "
            f"inventory={report['post_autonomy_state'].get('inventory_count')} "
            f"equipped_slots={[x.get('slot') for x in report['equipped_gear_after_autonomy']]}",
            flush=True,
        )
        # Prove the user-specified starter route and the first real kill/XP
        # before treating level five as autonomous acceptance or using the
        # connection for the independent post-progression knowledge crawl.
        if level_target_verified:
            baseline_for_audit = report["autonomous_baseline"]
            command_rows_for_audit = [
                dict(row) for row in brain.db.conn.execute(
                    """
                    SELECT id, ts, command, outcome, response_excerpt
                    FROM command_log WHERE id > ? ORDER BY id ASC LIMIT 12000
                    """,
                    (int(baseline_for_audit.get("command_log_max_id") or 0),),
                ).fetchall()
            ]
            kill_now = int(brain.db.conn.execute("SELECT COUNT(*) FROM kill_history").fetchone()[0])
            kill_xp_now = int(brain.db.conn.execute("SELECT COALESCE(SUM(xp_gained), 0) FROM kill_history").fetchone()[0])
            report["level5_acceptance"] = evaluate_level5_acceptance(
                target_level_verified=level_target_verified,
                return_to_avatar_step=brain.db.get_bootstrap_step("return_to_avatar"),
                equipped_gear=brain.db.get_equipped_gear(),
                commands=command_rows_for_audit,
                kill_count_delta=kill_now - int(baseline_for_audit.get("kill_history_count") or 0),
                kill_xp_delta=kill_xp_now - int(baseline_for_audit.get("kill_history_xp") or 0),
            )
        else:
            report["level5_acceptance"] = {
                "passed": False,
                "checks": {},
                "failed_checks": ["server_score_did_not_confirm_level_5"],
            }
        if level_target_verified and report["level5_acceptance"].get("passed"):
            readiness = report.get("knowledge_readiness_before_live") or {}
            counts = readiness.get("counts") or {}
            help_topics_count = int(counts.get("help_topics") or 0)
            manifest_count = int(counts.get("hlist_manifest") or 0)
            if manifest_count > 0 and help_topics_count >= manifest_count:
                report["help_crawl"] = {
                    "is_complete": True,
                    "skipped": True,
                    "reason": "static_hlist_corpus_already_complete",
                    "help_topics": help_topics_count,
                    "hlist_manifest": manifest_count,
                }
                report["knowledge_readiness_after_crawl"] = readiness
                report["world_intelligence_after_crawl"] = brain.world_intel.get_summary()
                print("LIVE_TEST: HLIST refresh skipped; complete static corpus already loaded", flush=True)
            else:
                print("LIVE_TEST: level five accepted; refreshing incomplete HLIST corpus", flush=True)
                try:
                    help_crawl = await session.run_hlist_crawl(
                        max_level=115,
                        refresh_hlist=True,
                        max_fetches=None,
                    )
                    report["help_crawl"] = help_crawl
                    report["knowledge_readiness_after_crawl"] = brain.inspect_persistent_knowledge()
                    report["world_intelligence_after_crawl"] = brain.world_intel.get_summary()
                except Exception as crawl_exc:
                    report["help_crawl"] = {
                        "is_complete": False,
                        "error": f"{type(crawl_exc).__name__}: {str(crawl_exc)[:500]}",
                    }
        else:
            help_crawl = {
                "is_complete": False,
                "deferred": True,
                "reason": (
                    "level_5_acceptance_not_reached"
                    if not level_target_verified
                    else "starter_route_or_kill_acceptance_incomplete"
                ),
            }
            report["help_crawl"] = help_crawl
        baseline_state = report["autonomous_baseline"]["character_state"]
        final_state = report["post_autonomy_state"]
        report["progression_delta"] = {
            "level_before": baseline_state.get("level"),
            "level_after": final_state.get("level"),
            "level_delta": (int(final_state.get("level") or 0) - int(baseline_state.get("level") or 0)),
            "xp_before": baseline_state.get("xp_cur"),
            "xp_after": final_state.get("xp_cur"),
            "xp_delta": (int(final_state.get("xp_cur") or 0) - int(baseline_state.get("xp_cur") or 0)),
            "equipped_slots_before": [x.get("slot") for x in report["autonomous_baseline"]["equipped_gear"]],
            "equipped_slots_after": [x.get("slot") for x in report["equipped_gear_after_autonomy"]],
            "inventory_count_before": baseline_state.get("inventory_count"),
            "inventory_count_after": final_state.get("inventory_count"),
        }
        progression_telemetry = report["level_progression"].get("final_telemetry") or {}
        commands_during_window = max(
            0,
            int(progression_telemetry.get("command_log_count") or 0)
            - int(report["autonomous_baseline"]["command_log_count"]),
        )
        decisions_during_window = max(
            0,
            int(progression_telemetry.get("decision_trace_count") or 0)
            - int(report["autonomous_baseline"]["decision_trace_count"]),
        )
        report["autonomous_evidence"] = {
            "commands_during_window": commands_during_window,
            "decision_traces_during_window": decisions_during_window,
            "command_log": [
                dict(row) for row in brain.db.conn.execute(
                    "SELECT * FROM command_log ORDER BY id DESC LIMIT 100"
                ).fetchall()
            ],
            "decision_traces": [
                dict(row) for row in brain.db.conn.execute(
                    "SELECT * FROM decision_traces ORDER BY seq DESC LIMIT 100"
                ).fetchall()
            ],
            "combat_log_count": int(progression_telemetry.get("combat_log_count") or 0),
            "combat_deaths": int(brain.db.conn.execute(
                "SELECT COUNT(*) FROM combat_logs WHERE result = 'death'"
            ).fetchone()[0]),
            "level_up_events": int(progression_telemetry.get("level_up_events") or 0),
        }
        autonomous_started = bool(report["autonomous_start"]["running"])
        autonomous_actions_observed = bool(commands_during_window > 0 and decisions_during_window > 0)
        report["autonomous_actions_observed"] = autonomous_actions_observed
        report["level_target_verified"] = level_target_verified
        report["autonomous_progression_completed"] = bool(
            autonomous_started
            and report.get("orchestrator_stopped_after_target")
            and not report["autonomous_end"]["paused_stuck"]
            and report["autonomous_end"]["transport_connected"]
            and report["autonomous_end"]["authenticated"]
            and autonomous_actions_observed
        )
        route_acceptance_passed = bool(report.get("level5_acceptance", {}).get("passed"))
        report["status"] = (
            "level_target_reached"
            if level_target_verified and route_acceptance_passed and report["autonomous_progression_completed"]
            else "level_target_reached_but_route_or_autonomy_health_failed"
            if level_target_verified
            else "level_target_not_reached"
        )
        report["research_session"] = brain.db.get_research_session(session.session_id)
        conn = brain.db.conn
        report["database_validation"] = {
            "integrity_check": conn.execute("PRAGMA integrity_check").fetchone()[0],
            "foreign_key_violations": len(conn.execute("PRAGMA foreign_key_check").fetchall()),
            "table_counts": {
                table: int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                for table in (
                    "command_captures", "command_log", "raw_logs", "decision_traces",
                    "telnet_capture_events", "research_sessions", "research_raw_observations",
                    "unknown_lines", "knowledge_claims", "verification_ledger",
                )
            },
        }
        report["state_validation"] = {
            "room_title_persisted": bool(report["character_state"].get("room_title")),
            "room_area_persisted": bool(report["character_state"].get("room_area")),
            "room_vnum_persisted": report["character_state"].get("room_vnum") is not None,
        }
        return report
    except Exception as exc:
        report["status"] = "runner_error"
        report["error_type"] = type(exc).__name__
        report["error"] = str(exc)[:1000]
        report["traceback"] = traceback.format_exc(limit=8)[-5000:]
        return report
    finally:
        report["commands_sent"] = len(send_times)
        report["command_intervals_seconds"] = [
            round(send_times[i] - send_times[i - 1], 3)
            for i in range(1, len(send_times))
        ]
        report["minimum_observed_interval_seconds"] = (
            min(report["command_intervals_seconds"])
            if report["command_intervals_seconds"] else None
        )
        report["ended_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if session is not None:
            try:
                if getattr(brain, "orchestrator", None) is not None:
                    brain.orchestrator.stop("live_test_window_complete", kill_switch=True)
                session.commands_sent = len(send_times)
                session._sync_session_row(status="closed", mark_ended=True)
                await session.close(reason="github_live_test_complete", send_quit=True)
            except Exception:
                pass
        try:
            status_task = getattr(getattr(brain, "orchestrator", None), "_status_task", None)
            if status_task is not None and not status_task.done():
                status_task.cancel()
        except Exception:
            pass
        try:
            conn = brain.db.conn
            report["final_database_validation"] = {
                "integrity_check": conn.execute("PRAGMA integrity_check").fetchone()[0],
                "foreign_key_violations": len(conn.execute("PRAGMA foreign_key_check").fetchall()),
                "table_counts": {
                    table: int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                    for table in (
                        "command_captures", "command_log", "raw_logs", "decision_traces",
                        "telnet_capture_events", "research_sessions", "research_raw_observations",
                        "unknown_lines", "knowledge_claims", "verification_ledger",
                        "hlist_manifest", "help_topics", "rooms", "room_exits",
                        "equipped_gear", "items", "combat_logs",
                    )
                },
            }
            report["final_character_state"] = brain.db.get_character_state()
            if session is not None:
                report["research_session_final"] = brain.db.get_research_session(session.session_id)
        except Exception as exc:
            report["final_database_validation_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        try:
            brain.db.conn.close()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.environ.get("DOD_MUD_HOST", "tdod.org"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("DOD_MUD_PORT", "4000")))
    parser.add_argument("--db", default="artifacts/dod_master.db")
    parser.add_argument("--profiles", default="dod_profiles.json")
    parser.add_argument("--credentials", default="dod_local_credentials.json")
    parser.add_argument("--env-file", default=None)
    parser.add_argument("--connect-timeout", type=float, default=10.0)
    parser.add_argument("--login-timeout", type=float, default=45.0)
    parser.add_argument("--startup-timeout", type=float, default=300.0)
    parser.add_argument("--target-level", type=int, default=5)
    parser.add_argument("--max-level-seconds", type=float, default=14_400.0)
    parser.add_argument("--max-idle-seconds", type=float, default=900.0)
    args = parser.parse_args()
    report = asyncio.run(run(args))
    out = Path("artifacts/live-botbrain-test-report.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, default=str))
    # Authentication/network failures must fail CI. Previously only an internal
    # Python exception returned nonzero, so a rejected login was reported green.
    # Individual MUD command responses are retained as findings; unsupported
    # commands do not invalidate the capture if the authenticated inspection ran.
    return 0 if report.get("status") == "level_target_reached" else 1


if __name__ == "__main__":
    raise SystemExit(main())
