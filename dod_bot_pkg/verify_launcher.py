"""Windows & cross-platform one-click autonomous verification launcher.

Starts/reuses BotBrain bound strictly to localhost, prevents duplicate BotBrain
processes, runs non-destructive DB pre-flight + backup, triggers BotBrain's
autonomous VerificationCoordinator via scoped authenticated endpoints, writes a
timestamped sanitized report, and safely shuts down only processes it owns.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.config import (
    BotConfig,
    ConfigSecurityError,
    load_profiles,
    resolve_bridge_config,
    scrub_log_text,
)

PID_FILENAME = "dod_verify_brain.pid.json"
DEFAULT_WAIT_MUDLET_SEC = 90.0
DEFAULT_MAX_DURATION_SEC = 300.0


def _http_request_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[dict[str, Any]] = None,
    bridge_token: str = "",
    timeout: float = 3.0,
) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {"Accept": "application/json"}
    data: Optional[bytes] = None
    if bridge_token:
        headers["X-Bridge-Token"] = bridge_token
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            obj = json.loads(raw) if raw.strip() else {}
            return int(resp.status), obj if isinstance(obj, dict) else {"raw": obj}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            obj = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            obj = {"error": raw or f"http_{exc.code}"}
        return int(exc.code), obj if isinstance(obj, dict) else {"error": str(obj)}


def _is_tcp_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_brain_health(host: str, port: int, timeout: float = 1.5) -> tuple[bool, Optional[dict[str, Any]]]:
    url = f"http://{host}:{int(port)}/bridge/health"
    try:
        status, data = _http_request_json(url, method="GET", timeout=timeout)
        if status == 200 and isinstance(data, dict) and data.get("service") == "dod_brain":
            return True, data
        return False, data
    except Exception:
        return False, None


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            res = subprocess.run(
                ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            out = (res.stdout or "").strip()
            return bool(out) and f'"{int(pid)}"' in out
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _get_process_cmdline(pid: int) -> Optional[str]:
    if pid <= 0:
        return None
    if sys.platform.startswith("linux"):
        proc_path = Path(f"/proc/{int(pid)}/cmdline")
        if proc_path.exists():
            try:
                raw = proc_path.read_bytes()
                return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            except OSError:
                return None
    if sys.platform == "win32":
        try:
            cmd = (
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", cmd],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            txt = (res.stdout or "").strip()
            return txt or None
        except Exception:
            return None
    try:
        res = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        txt = (res.stdout or "").strip()
        return txt or None
    except Exception:
        return None


def _terminate_pid_if_bot_brain(pid: int) -> tuple[bool, str]:
    if not _is_pid_running(pid):
        return True, "process_already_exited"
    cmdline = _get_process_cmdline(pid)
    if cmdline is None or "dod_bot_pkg.brain" not in cmdline:
        return False, "refused_unrelated_or_unverified_pid"
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
        else:
            os.kill(int(pid), 15)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and _is_pid_running(pid):
                time.sleep(0.1)
            if _is_pid_running(pid):
                os.kill(int(pid), 9)
        return True, "terminated_bot_brain"
    except Exception as exc:
        return False, f"terminate_failed:{type(exc).__name__}"


def run_preflight_checks(
    bot_dir: Path,
    *,
    port_override: Optional[int] = None,
    create_db_backup: bool = True,
) -> dict[str, Any]:
    """Validate Python/deps/config/DB read-only and snapshot DB before live checks."""
    issues: list[str] = []
    if sys.version_info < (3, 10):
        issues.append(f"Python >= 3.10 required (found {sys.version.split()[0]})")

    resolved_dir = bot_dir.resolve()
    env_file = resolved_dir / ".env"
    profiles_file = resolved_dir / "dod_profiles.json"
    db_file = resolved_dir / "dod_master.db"

    cfg = BotConfig(
        env_file=str(env_file),
        db_path=str(db_file),
        profiles_path=str(profiles_file),
    )
    bridge_cfg = resolve_bridge_config(cfg)
    listen_port = int(port_override or bridge_cfg["port"] or 4765)
    bridge_token = str(bridge_cfg["bridge_token"] or "")

    profiles_ok = True
    try:
        load_profiles(profiles_file)
    except ConfigSecurityError as exc:
        profiles_ok = False
        issues.append(f"Profile config error: {exc}")
    except Exception as exc:
        profiles_ok = False
        issues.append(f"Failed reading dod_profiles.json: {type(exc).__name__}")

    db_status = "missing_will_initialize_on_brain_start"
    backup_path: Optional[str] = None
    if db_file.exists():
        src_conn: Optional[sqlite3.Connection] = None
        dst_conn: Optional[sqlite3.Connection] = None
        try:
            src_uri = f"file:{db_file.as_posix()}?mode=ro"
            src_conn = sqlite3.connect(src_uri, uri=True, timeout=5.0)
            row = src_conn.execute("PRAGMA quick_check").fetchone()
            qc = str(row[0]) if row else "unknown"
            db_status = f"ok ({qc})" if qc == "ok" else f"check_warning ({qc})"
            if qc != "ok":
                issues.append(f"SQLite quick_check returned {qc!r}")
            if create_db_backup and qc == "ok":
                backup_dir = resolved_dir / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                bk_file = backup_dir / f"dod_master_pre_verify_{ts}.db"
                dst_conn = sqlite3.connect(str(bk_file))
                src_conn.backup(dst_conn)
                backup_path = str(bk_file)
        except sqlite3.Error as exc:
            db_status = f"error ({type(exc).__name__})"
            issues.append(f"SQLite pre-flight read failed: {type(exc).__name__}")
        finally:
            if dst_conn is not None:
                try:
                    dst_conn.close()
                except Exception:
                    pass
            if src_conn is not None:
                try:
                    src_conn.close()
                except Exception:
                    pass

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "bot_dir": str(resolved_dir),
        "python_version": sys.version.split()[0],
        "host": "127.0.0.1",
        "port": listen_port,
        "auth_configured": bool(bridge_token),
        "bridge_token": bridge_token,
        "env_exists": env_file.exists(),
        "profiles_ok": profiles_ok,
        "db_exists": db_file.exists(),
        "db_status": db_status,
        "backup_path": backup_path,
    }


def _read_pid_file(pid_path: Path) -> Optional[dict[str, Any]]:
    if not pid_path.exists():
        return None
    try:
        data = json.loads(pid_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_pid_file(pid_path: Path, payload: dict[str, Any]) -> None:
    pid_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def stop_launched_verification(bot_dir: Path, *, port_override: Optional[int] = None) -> int:
    """Safely stop active verification and terminate ONLY a launcher-owned BotBrain PID."""
    resolved_dir = bot_dir.resolve()
    pid_path = resolved_dir / PID_FILENAME
    preflight = run_preflight_checks(
        resolved_dir, port_override=port_override, create_db_backup=False
    )
    bridge_token = preflight["bridge_token"]
    port = int(preflight["port"])

    pid_info = _read_pid_file(pid_path)
    if pid_info and isinstance(pid_info.get("port"), int):
        port = int(port_override or pid_info["port"])

    # Always attempt scoped HTTP /bridge/verify/stop if a BotBrain is listening on localhost
    is_brain, _ = _probe_brain_health("127.0.0.1", port, timeout=1.5)
    if is_brain:
        try:
            st, _ = _http_request_json(
                f"http://127.0.0.1:{port}/bridge/verify/stop",
                method="POST",
                payload={},
                bridge_token=bridge_token,
                timeout=3.0,
            )
            if st == 200:
                print(f"[DoD-Verify] Sent stop & #botstop signal to BotBrain on 127.0.0.1:{port}.")
            elif st == 401:
                print("[DoD-Verify] Warning: /bridge/verify/stop returned 401 (check DOD_BRIDGE_TOKEN).")
        except Exception:
            pass

    if not pid_info:
        print("[DoD-Verify] No launcher PID file found; nothing to terminate.")
        return 0

    pid = int(pid_info.get("pid") or 0)
    ok, msg = _terminate_pid_if_bot_brain(pid)
    if ok:
        try:
            pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        print(f"[DoD-Verify] Shutdown complete ({msg}, pid={pid}).")
        return 0

    print(
        f"[DoD-Verify] Refused terminating PID {pid} ({msg}); left process untouched and cleared lockfile."
    )
    if not _is_pid_running(pid):
        try:
            pid_path.unlink(missing_ok=True)
        except OSError:
            pass
    return 1


def _maybe_start_ngrok(port: int, auth_configured: bool) -> tuple[Optional[subprocess.Popen[bytes]], dict[str, Any]]:
    if not auth_configured:
        return None, {
            "requested": True,
            "active": False,
            "reason": "refused_ngrok_without_DOD_BRIDGE_TOKEN",
        }
    ngrok_bin = shutil.which("ngrok")
    if not ngrok_bin:
        return None, {
            "requested": True,
            "active": False,
            "reason": "ngrok_binary_not_found_in_PATH",
        }
    try:
        proc = subprocess.Popen(
            [ngrok_bin, "http", f"127.0.0.1:{int(port)}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        return None, {
            "requested": True,
            "active": False,
            "reason": f"ngrok_launch_failed:{type(exc).__name__}",
        }

    tunnel_url: Optional[str] = None
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and proc.poll() is None:
        try:
            status, obj = _http_request_json("http://127.0.0.1:4040/api/tunnels", timeout=1.0)
            if status == 200 and isinstance(obj.get("tunnels"), list):
                for t in obj["tunnels"]:
                    pub = str(t.get("public_url") or "")
                    if pub.startswith("https://"):
                        tunnel_url = pub
                        break
            if tunnel_url:
                break
        except Exception:
            pass
        time.sleep(0.4)

    if proc.poll() is not None or not tunnel_url:
        try:
            proc.terminate()
        except Exception:
            pass
        return None, {
            "requested": True,
            "active": False,
            "reason": "ngrok_tunnel_unavailable_check_authtoken",
        }
    return proc, {
        "requested": True,
        "active": True,
        "https_url": tunnel_url,
    }


def run_offline_replay_sim_report(
    bot_dir: Path,
    *,
    seed: int = 4242,
) -> dict[str, Any]:
    """Run the isolated offline Telnet replay & simulation suite and write a sanitized report."""
    from dod_bot_pkg.replay_sim import run_all_simulation_scenarios

    resolved_dir = bot_dir.resolve()
    summary = run_all_simulation_scenarios(None, seed=int(seed))
    now_local = datetime.now()
    now_utc = datetime.now(timezone.utc)
    reports_sub = resolved_dir / "reports"
    reports_sub.mkdir(parents=True, exist_ok=True)
    ts_slug = now_local.strftime("%Y%m%d_%H%M%S")
    stamped_path = reports_sub / f"Replay_Sim_Report_{ts_slug}.txt"
    latest_path = resolved_dir / "Replay_Sim_Report_Latest.txt"

    lines: list[str] = [
        "================================================================================",
        "  DAWN OF DEMISE BOT - OFFLINE TELNET REPLAY & SIMULATION REPORT (SANITIZED)",
        "================================================================================",
        f"Generated (local) : {now_local.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Generated (UTC)   : {now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        "Execution Mode    : replay_sim (100% offline sandbox; ZERO live MUD traffic)",
        "Provenance        : replay / simulated (NEVER counts as live MUD verification)",
        f"Seed              : {summary['seed']}",
        f"Scenarios         : {summary['scenarios_passed']}/{summary['total_scenarios']} PASS",
        f"Checks            : {summary['checks_passed']} pass, {summary['checks_failed']} fail",
        f"Defects           : {len(summary['defects'])}",
        "",
        "SCENARIO RESULTS",
        "--------------------------------------------------------------------------------",
    ]
    for r in summary["results"]:
        lines.append(
            f"[{r['status']:4s}] {r['scenario']} "
            f"(mode={r['mode']}, provenance={r['provenance']}, steps={r['steps_executed']}, cmds={r['commands_issued']})"
        )
        for d in r.get("defects") or []:
            lines.append(f"    DEFECT: {d}")
    lines.append("================================================================================")
    report_text = scrub_log_text("\n".join(lines) + "\n")
    stamped_path.write_text(report_text, encoding="utf-8")
    latest_path.write_text(report_text, encoding="utf-8")
    print(
        f"[Replay/Sim] Seed={summary['seed']} | Scenarios={summary['scenarios_passed']}/{summary['total_scenarios']} PASS | "
        f"Checks={summary['checks_passed']} pass, {summary['checks_failed']} fail (provenance=simulated)"
    )
    print(f"[Report] Timestamped: {stamped_path}")
    print(f"[Report] Latest:      {latest_path}")
    return {
        "ok": bool(summary["all_passed"]),
        "summary": summary,
        "report_path": str(stamped_path),
        "latest_report_path": str(latest_path),
        "report_text": report_text,
    }


def launch_autonomous_verification(
    bot_dir: Path,
    *,
    port_override: Optional[int] = None,
    wait_mudlet_sec: float = DEFAULT_WAIT_MUDLET_SEC,
    force: bool = False,
    allow_state_changing: bool = True,
    allow_combat: bool = True,
    max_duration_sec: float = DEFAULT_MAX_DURATION_SEC,
    enable_ngrok: bool = False,
    keep_brain_running: bool = False,
) -> dict[str, Any]:
    resolved_dir = bot_dir.resolve()
    pid_path = resolved_dir / PID_FILENAME

    print("========================================================================")
    print("  Dawn of Demise Bot - One-Click Autonomous Verification")
    print("========================================================================")

    pre = run_preflight_checks(resolved_dir, port_override=port_override, create_db_backup=True)
    if not pre["ok"]:
        for iss in pre["issues"]:
            print(f"[ERROR] {iss}")
        return {"ok": False, "error": "; ".join(pre["issues"]), "preflight": pre}

    port = int(pre["port"])
    bridge_token = str(pre["bridge_token"])
    print(f"[Pre-Flight] Dir={resolved_dir}")
    print(
        f"[Pre-Flight] Python={pre['python_version']} | DB={pre['db_status']} | AuthRequired={pre['auth_configured']}"
    )
    if pre["backup_path"]:
        print(f"[Pre-Flight] Non-destructive DB backup created: {pre['backup_path']}")

    stale_pid_info = _read_pid_file(pid_path)
    if stale_pid_info:
        old_pid = int(stale_pid_info.get("pid") or 0)
        if not _is_pid_running(old_pid):
            try:
                pid_path.unlink(missing_ok=True)
            except OSError:
                pass

    brain_proc: Optional[subprocess.Popen[bytes]] = None
    started_by_launcher = False
    ngrok_proc: Optional[subprocess.Popen[bytes]] = None

    try:
        is_brain, health = _probe_brain_health("127.0.0.1", port, timeout=1.5)
        if is_brain:
            print(
                f"[Brain] Reusing existing BotBrain on 127.0.0.1:{port} (transport={health.get('transport_mode') if health else 'unknown'})."
            )
            st_code, st_resp = _http_request_json(
                f"http://127.0.0.1:{port}/bridge/verify/status",
                method="GET",
                bridge_token=bridge_token,
                timeout=3.0,
            )
            if st_code == 401:
                msg = (
                    "Existing BotBrain rejected bridge authentication (HTTP 401). "
                    "Ensure DOD_BRIDGE_TOKEN in .env matches the running BotBrain."
                )
                print(f"[ERROR] {msg}")
                return {"ok": False, "error": msg, "preflight": pre}
            if st_code != 200:
                msg = f"Existing BotBrain /bridge/verify/status returned HTTP {st_code}."
                print(f"[ERROR] {msg}")
                return {"ok": False, "error": msg, "preflight": pre}
        elif _is_tcp_port_open("127.0.0.1", port, timeout=0.5):
            msg = (
                f"Port 127.0.0.1:{port} is already occupied by a non-BotBrain service. "
                "Refusing to terminate unrelated process; free the port or pass --port."
            )
            print(f"[ERROR] {msg}")
            return {"ok": False, "error": msg, "preflight": pre}
        else:
            child_env = os.environ.copy()
            pkg_root = Path(__file__).resolve().parent.parent
            pp_parts = [str(resolved_dir)]
            if str(pkg_root) not in pp_parts:
                pp_parts.append(str(pkg_root))
            existing_pp = child_env.get("PYTHONPATH", "")
            if existing_pp:
                pp_parts.append(existing_pp)
            child_env["PYTHONPATH"] = os.pathsep.join(pp_parts)
            if port_override is not None:
                child_env["DOD_BRIDGE_PORT"] = str(port)
            print(f"[Brain] Starting BotBrain bound strictly to 127.0.0.1:{port}...")
            brain_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "dod_bot_pkg.brain",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                cwd=str(resolved_dir),
                env=child_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            started_by_launcher = True
            _write_pid_file(
                pid_path,
                {
                    "pid": brain_proc.pid,
                    "host": "127.0.0.1",
                    "port": port,
                    "bot_dir": str(resolved_dir),
                    "cmd_marker": "dod_bot_pkg.brain",
                    "started_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            ready = False
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if brain_proc.poll() is not None:
                    err_txt = ""
                    if brain_proc.stderr is not None:
                        err_txt = scrub_log_text(
                            brain_proc.stderr.read().decode("utf-8", errors="replace"),
                            [bridge_token] if bridge_token else [],
                        ).strip()
                    msg = f"BotBrain exited unexpectedly during startup (rc={brain_proc.returncode}): {err_txt or 'no stderr'}"
                    print(f"[ERROR] {msg}")
                    return {"ok": False, "error": msg, "preflight": pre}
                ok_h, _ = _probe_brain_health("127.0.0.1", port, timeout=1.0)
                if ok_h:
                    ready = True
                    break
                time.sleep(0.25)
            if not ready:
                msg = f"Timed out waiting for BotBrain health endpoint on 127.0.0.1:{port}."
                print(f"[ERROR] {msg}")
                return {"ok": False, "error": msg, "preflight": pre}
            print(f"[Brain] BotBrain ready on 127.0.0.1:{port} (pid={brain_proc.pid}).")

        ngrok_info: dict[str, Any] = {"requested": False, "active": False}
        if enable_ngrok:
            ngrok_proc, ngrok_info = _maybe_start_ngrok(port, pre["auth_configured"])
            if ngrok_info.get("active"):
                print(
                    f"[Tunnel] Authenticated ngrok HTTPS tunnel active: {ngrok_info['https_url']}"
                )
            else:
                print(f"[Tunnel] Ngrok unavailable ({ngrok_info.get('reason')}); continuing localhost-only.")

        # Wait for Mudlet connection if requested
        wait_deadline = time.monotonic() + max(0.0, float(wait_mudlet_sec))
        prompted_wait = False
        mudlet_connected = False
        while True:
            st_code, st_resp = _http_request_json(
                f"http://127.0.0.1:{port}/bridge/verify/status",
                method="GET",
                bridge_token=bridge_token,
                timeout=3.0,
            )
            if st_code == 200 and (st_resp.get("mudlet_connected") or st_resp.get("bridge_connected")):
                mudlet_connected = True
                print(
                    f"[Bridge] Mudlet connected via {st_resp.get('transport_mode')} (logged_in={st_resp.get('mud_logged_in')})."
                )
                break
            if time.monotonic() >= wait_deadline:
                break
            if not prompted_wait:
                print(
                    f"[Bridge] Waiting up to {int(wait_mudlet_sec)}s for Mudlet connection "
                    "(run #botconnect in Mudlet). BotBrain will run local checks either way..."
                )
                prompted_wait = True
            time.sleep(1.0)

        if not mudlet_connected and float(wait_mudlet_sec) > 0:
            print(
                "[Bridge] Mudlet not connected yet; running bridge/local checks and recording live MUD tests as BLOCKED."
            )

        # Trigger autonomous verification inside BotBrain
        start_code, start_resp = _http_request_json(
            f"http://127.0.0.1:{port}/bridge/verify/start",
            method="POST",
            payload={
                "resume": True,
                "force": bool(force),
                "allow_state_changing": bool(allow_state_changing),
                "allow_combat": bool(allow_combat),
                "max_duration_sec": float(max_duration_sec),
            },
            bridge_token=bridge_token,
            timeout=5.0,
        )
        if start_code not in (200, 409) or (start_code == 409 and start_resp.get("blocked") and not start_resp.get("already_running")):
            reason = start_resp.get("reason") or start_resp.get("error") or f"http_{start_code}"
            msg = f"Verification start rejected ({reason})."
            print(f"[ERROR] {msg}")
            return {"ok": False, "error": msg, "preflight": pre, "start_response": start_resp}

        run_id = start_resp.get("run_id")
        print(f"[Verify] Autonomous verification started (run_id={run_id}). #botstop halts immediately.")

        last_test_seen: Optional[str] = None
        poll_deadline = time.monotonic() + float(max_duration_sec) + 30.0
        while time.monotonic() < poll_deadline:
            st_code, st_resp = _http_request_json(
                f"http://127.0.0.1:{port}/bridge/verify/status",
                method="GET",
                bridge_token=bridge_token,
                timeout=3.0,
            )
            if st_code != 200:
                time.sleep(0.5)
                continue
            cur_test = st_resp.get("active_test_id")
            if cur_test and cur_test != last_test_seen:
                last_test_seen = str(cur_test)
                print(f"[Verify] Running: {last_test_seen}")
            if not st_resp.get("running"):
                break
            time.sleep(0.5)

        rep_code, rep_resp = _http_request_json(
            f"http://127.0.0.1:{port}/bridge/verify/report",
            method="GET",
            bridge_token=bridge_token,
            timeout=10.0,
        )
        if rep_code != 200:
            msg = f"Failed to retrieve final sanitized verification report (HTTP {rep_code})."
            print(f"[ERROR] {msg}")
            return {"ok": False, "error": msg, "preflight": pre}

        summary = rep_resp.get("summary") or {}
        counts = summary.get("counts") or {}
        print("------------------------------------------------------------------------")
        print(
            "[Result] PASS={PASS} PARTIAL={PARTIAL} FAIL={FAIL} BLOCKED={BLOCKED} NOT_TESTED={NOT_TESTED}".format(
                PASS=counts.get("PASS", 0),
                PARTIAL=counts.get("PARTIAL", 0),
                FAIL=counts.get("FAIL", 0),
                BLOCKED=counts.get("BLOCKED", 0),
                NOT_TESTED=counts.get("NOT_TESTED", 0),
            )
        )
        rs_counts = summary.get("replay_sim_counts")
        if isinstance(rs_counts, dict):
            print(
                "[Replay/Sim] PASS={PASS} FAIL={FAIL} (offline sandbox; separate from live MUD)".format(
                    PASS=rs_counts.get("PASS", 0),
                    FAIL=rs_counts.get("FAIL", 0),
                )
            )
        print(f"[Report] Timestamped: {rep_resp.get('report_path')}")
        print(f"[Report] Latest:      {rep_resp.get('latest_report_path')}")
        print("------------------------------------------------------------------------")

        return {
            "ok": True,
            "run_id": run_id,
            "preflight": {k: v for k, v in pre.items() if k != "bridge_token"},
            "ngrok": ngrok_info,
            "summary": summary,
            "report_path": rep_resp.get("report_path"),
            "latest_report_path": rep_resp.get("latest_report_path"),
            "report_text": rep_resp.get("report_text"),
        }
    except KeyboardInterrupt:
        print("\n[DoD-Verify] Interrupted by user; halting BotBrain verification cleanly...")
        try:
            _http_request_json(
                f"http://127.0.0.1:{port}/bridge/verify/stop",
                method="POST",
                payload={},
                bridge_token=bridge_token,
                timeout=3.0,
            )
        except Exception:
            pass
        return {"ok": False, "error": "interrupted_by_user", "preflight": pre}
    finally:
        if ngrok_proc is not None:
            try:
                ngrok_proc.terminate()
                ngrok_proc.wait(timeout=3.0)
            except Exception:
                try:
                    ngrok_proc.kill()
                except Exception:
                    pass
        if started_by_launcher and brain_proc is not None and not keep_brain_running:
            try:
                _http_request_json(
                    f"http://127.0.0.1:{port}/bridge/verify/stop",
                    method="POST",
                    payload={},
                    bridge_token=bridge_token,
                    timeout=2.0,
                )
            except Exception:
                pass
            if brain_proc.poll() is None:
                brain_proc.terminate()
                try:
                    brain_proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    brain_proc.kill()
                    brain_proc.wait(timeout=3.0)
            if brain_proc.stderr is not None:
                try:
                    brain_proc.stderr.close()
                except Exception:
                    pass
            try:
                pid_path.unlink(missing_ok=True)
            except OSError:
                pass
        elif brain_proc is not None and brain_proc.stderr is not None:
            try:
                brain_proc.stderr.close()
            except Exception:
                pass


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Dawn of Demise Bot Autonomous Verification Launcher"
    )
    parser.add_argument("--dir", default=".", help="Bot root directory (default: current directory)")
    parser.add_argument("--port", type=int, default=None, help="Override BotBrain localhost bridge port")
    parser.add_argument(
        "--wait-mudlet-sec",
        type=float,
        default=DEFAULT_WAIT_MUDLET_SEC,
        help="Seconds to wait for Mudlet #botconnect before running local-only checks",
    )
    parser.add_argument("--no-wait", action="store_true", help="Do not wait for Mudlet before starting")
    parser.add_argument("--force", action="store_true", help="Re-run already passed tests instead of resuming")
    parser.add_argument(
        "--no-state-changing",
        action="store_true",
        help="Disable state-changing tests (read-only + local checks only)",
    )
    parser.add_argument("--no-combat", action="store_true", help="Disable live safe combat observation")
    parser.add_argument(
        "--max-duration-sec",
        type=float,
        default=DEFAULT_MAX_DURATION_SEC,
        help="Maximum autonomous verification run duration in seconds",
    )
    parser.add_argument(
        "--enable-ngrok",
        action="store_true",
        help="Start authenticated ngrok HTTPS tunnel ONLY if DOD_BRIDGE_TOKEN is set",
    )
    parser.add_argument(
        "--keep-brain-running",
        action="store_true",
        help="Keep launcher-started BotBrain running after verification completes",
    )
    parser.add_argument(
        "--replay-sim-only",
        action="store_true",
        help="Run only the isolated offline Telnet replay & closed-loop simulation suite",
    )
    parser.add_argument(
        "--sim-seed",
        type=int,
        default=4242,
        help="Deterministic PRNG seed for offline replay/simulation suite (default: 4242)",
    )
    parser.add_argument(
        "--stop",
        action="store_true",
        help="Stop active verification and safely shut down launcher-owned BotBrain",
    )
    args = parser.parse_args(argv)

    bot_dir = Path(str(args.dir).rstrip('"') or ".")
    if args.stop:
        return stop_launched_verification(bot_dir, port_override=args.port)
    if args.replay_sim_only:
        res_sim = run_offline_replay_sim_report(bot_dir, seed=int(args.sim_seed))
        return 0 if res_sim.get("ok") else 1

    wait_sec = 0.0 if args.no_wait else float(args.wait_mudlet_sec)
    res = launch_autonomous_verification(
        bot_dir,
        port_override=args.port,
        wait_mudlet_sec=wait_sec,
        force=bool(args.force),
        allow_state_changing=not bool(args.no_state_changing),
        allow_combat=not bool(args.no_combat),
        max_duration_sec=float(args.max_duration_sec),
        enable_ngrok=bool(args.enable_ngrok),
        keep_brain_running=bool(args.keep_brain_running),
    )
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
