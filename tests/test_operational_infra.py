"""Tests for operational infrastructure, Brain lifecycle, DB safety, and 5-state detection."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.config import (
    BotConfig,
    parse_env_file,
    resolve_bridge_config,
    resolve_db_path,
    switch_active_character_profile,
)
from dod_bot_pkg.db import BotDatabase, inspect_sqlite_readonly
from dod_bot_pkg.dev_research import check_dev_research_readiness_nonmutating
from dod_bot_pkg.verify_launcher import (
    BRAIN_PID_FILENAME,
    _http_request_json,
    _terminate_pid_if_bot_brain,
    get_brain_runtime_status,
    run_full_diagnostics,
    run_preflight_checks,
    start_bot_brain,
    stop_bot_brain,
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_temp_workspace(root: Path, *, create_db: bool = False) -> Path:
    profiles_data = {
        "active_character": "loriska",
        "research_character": "kaelindra",
        "credentials_file": "dod_local_credentials.json",
        "trusted_players": [],
        "profiles": {
            "loriska": {"name": "Loriska", "race": "Human", "class_name": "Warrior"},
            "kaelindra": {"name": "Kaelindra", "race": "Half-Elf", "class_name": "Ranger"},
            "example_char": {"name": "ExampleChar"},
        },
    }
    (root / "dod_profiles.json").write_text(json.dumps(profiles_data, indent=2), encoding="utf-8")
    (root / ".gitignore").write_text("dod_local_credentials.json\n.env\n", encoding="utf-8")
    db_path = root / "custom_dod.db"
    if create_db:
        db = BotDatabase(str(db_path))
        db.close()
    return db_path


class OperationalInfraTests(unittest.TestCase):
    def test_nonmutating_status_and_validation_never_create_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = _seed_temp_workspace(root, create_db=False)
            self.assertFalse(db_path.exists())

            readiness = check_dev_research_readiness_nonmutating(
                profiles_path=root / "dod_profiles.json",
                credentials_path=root / "dod_local_credentials.json",
                db_path=db_path,
                env_file=root / ".env",
            )
            self.assertFalse(readiness["database"]["exists"])
            self.assertFalse(db_path.exists())

            runtime = get_brain_runtime_status(root, port_override=_find_free_port(), db_path_override=db_path)
            self.assertEqual(runtime["overall_state"], "db_unavailable")
            self.assertFalse(runtime["database"]["exists"])
            self.assertFalse(db_path.exists())

            cli_res = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "dod_bot_pkg.dev_research",
                    "--profiles",
                    str(root / "dod_profiles.json"),
                    "--credentials",
                    str(root / "dod_local_credentials.json"),
                    "--db",
                    str(db_path),
                    "--env-file",
                    str(root / ".env"),
                    "--validate-credentials",
                ],
                cwd=str(Path(__file__).resolve().parent.parent),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
            self.assertFalse(db_path.exists(), "--validate-credentials must never create DB")

    def test_corrupt_sqlite_db_detected_and_refused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = _seed_temp_workspace(root, create_db=False)
            corrupt_bytes = b"THIS IS NOT A VALID SQLITE DATABASE"
            db_path.write_bytes(corrupt_bytes)

            info = inspect_sqlite_readonly(db_path)
            self.assertTrue(info["exists"])
            self.assertFalse(info["ok"])
            self.assertEqual(info["status"], "corrupt")

            runtime = get_brain_runtime_status(root, port_override=_find_free_port(), db_path_override=db_path)
            self.assertEqual(runtime["overall_state"], "db_unavailable")

            start_res = start_bot_brain(root, port_override=_find_free_port(), db_path_override=db_path)
            self.assertFalse(start_res["ok"])
            self.assertEqual(db_path.read_bytes(), corrupt_bytes, "Corrupt DB must never be overwritten")

    def test_resolve_db_path_and_switch_active_character(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _seed_temp_workspace(root, create_db=False)
            env_file = root / ".env"
            env_file.write_text('DOD_DB_PATH="from_env_file.db"\n', encoding="utf-8")
            cfg = BotConfig(env_file=str(env_file), db_path="dod_master.db")

            self.assertEqual(resolve_db_path(cfg, env={}).name, "from_env_file.db")
            self.assertEqual(resolve_db_path(cfg, env={"DOD_DB_PATH": "override.db"}).name, "override.db")
            self.assertEqual(
                resolve_db_path(cfg, env={"DOD_DB_PATH": "override.db"}, explicit_db_path="cli.db").name,
                "cli.db",
            )
            if os.name != "nt":
                self.assertEqual(
                    resolve_db_path(cfg, env={"DOD_DB_PATH": r"C:\Users\shotu\Desktop\DodBot"}).name,
                    "dod_master.db",
                )
                self.assertEqual(
                    resolve_db_path(cfg, env={"DOD_DB_PATH": r"C:\Users\shotu\Desktop\DodBot\custom_master.db"}),
                    root / "custom_master.db",
                )

            sw = switch_active_character_profile(root / "dod_profiles.json", "kaelindra")
            self.assertEqual(sw["previous_active_character"], "loriska")
            self.assertEqual(sw["active_character"], "kaelindra")
            parsed = json.loads((root / "dod_profiles.json").read_text(encoding="utf-8"))
            self.assertEqual(parsed["active_character"], "kaelindra")
            self.assertIn("loriska", parsed["profiles"])

            with self.assertRaises(ValueError):
                switch_active_character_profile(root / "dod_profiles.json", "example_char")

    def test_pid_ownership_refuses_unrelated_process(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            ok, msg = _terminate_pid_if_bot_brain(proc.pid)
            self.assertFalse(ok)
            self.assertIn("refused_unrelated", msg)
            self.assertIsNone(proc.poll(), "Unrelated process must remain untouched")
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_brain_subprocess_lifecycle_auth_control_and_mudlet_disconnect(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = _seed_temp_workspace(root, create_db=True)
            port = _find_free_port()
            token = "test-bridge-token-9988"
            (root / ".env").write_text(
                f"DOD_BRIDGE_PORT={port}\nDOD_BRIDGE_TOKEN={token}\nDOD_DB_PATH={db_path}\n",
                encoding="utf-8",
            )
            # Ensure dod_bot_pkg is importable cleanly when cwd=temp_dir
            pkg_link = root / "dod_bot_pkg"
            try:
                os.symlink(str(repo_root / "dod_bot_pkg"), str(pkg_link))
            except OSError:
                shutil.copytree(repo_root / "dod_bot_pkg", pkg_link)

            try:
                start_res = start_bot_brain(
                    root,
                    port_override=port,
                    db_path_override=db_path,
                    require_existing_db=True,
                )
                self.assertTrue(start_res["ok"], start_res)
                self.assertTrue(Path(start_res["backup_path"]).exists())
                self.assertTrue((root / BRAIN_PID_FILENAME).exists())

                # Verify /bridge/health hides session_id and shows bridge_disconnected
                st_h, health = _http_request_json(f"http://127.0.0.1:{port}/bridge/health")
                self.assertEqual(st_h, 200)
                self.assertNotIn("session_id", health)
                self.assertEqual(health["operational_state"], "bridge_disconnected")

                # Verify /bridge/status rejects missing token and accepts valid token
                st_no_auth, _ = _http_request_json(f"http://127.0.0.1:{port}/bridge/status")
                self.assertEqual(st_no_auth, 401)
                st_auth, status_obj = _http_request_json(
                    f"http://127.0.0.1:{port}/bridge/status",
                    bridge_token=token,
                )
                self.assertEqual(st_auth, 200)
                self.assertEqual(status_obj["operational_state"], "bridge_disconnected")

                # botstart before Mudlet connects must fail cleanly (409 bridge_disconnected)
                st_bs, resp_bs = _http_request_json(
                    f"http://127.0.0.1:{port}/bridge/control",
                    method="POST",
                    payload={"action": "botstart"},
                    bridge_token=token,
                )
                self.assertEqual(st_bs, 409)
                self.assertEqual(resp_bs["error"], "bridge_disconnected")

                # Simulated Mudlet HTTP connect -> game_disconnected -> disconnect_mudlet -> bridge_disconnected
                st_conn, conn_obj = _http_request_json(
                    f"http://127.0.0.1:{port}/bridge/connect",
                    method="POST",
                    payload={"client": "Mudlet-5.0.2", "bridge_version": "test"},
                    bridge_token=token,
                )
                self.assertEqual(st_conn, 200)
                self.assertTrue(conn_obj["ok"])

                st_auth2, status_obj2 = _http_request_json(
                    f"http://127.0.0.1:{port}/bridge/status",
                    bridge_token=token,
                )
                self.assertEqual(st_auth2, 200)
                self.assertTrue(status_obj2["bridge_connected"])
                self.assertIn(status_obj2["operational_state"], ("game_disconnected", "bot_stopped"))

                st_disc, disc_obj = _http_request_json(
                    f"http://127.0.0.1:{port}/bridge/control",
                    method="POST",
                    payload={"action": "disconnect_mudlet", "reason": "test_disconnect"},
                    bridge_token=token,
                )
                self.assertEqual(st_disc, 200)
                self.assertFalse(disc_obj["status"]["bridge_connected"])
                self.assertTrue(disc_obj["status"]["kill_switch"])
                self.assertEqual(disc_obj["status"]["operational_state"], "bridge_disconnected")

                # Full diagnostics while Brain is up
                diag = run_full_diagnostics(root, port_override=port, db_path_override=db_path)
                self.assertTrue(diag["runtime"]["brain"]["listening"])
                self.assertGreaterEqual(len(diag["backups"]), 1)
            finally:
                stop_res = stop_bot_brain(root, port_override=port)
                self.assertTrue(stop_res["ok"], stop_res)
                self.assertFalse((root / BRAIN_PID_FILENAME).exists())

            after = get_brain_runtime_status(root, port_override=port, db_path_override=db_path)
            self.assertEqual(after["overall_state"], "brain_offline_or_failed")

    def test_launchers_lua_and_gitignore_contracts(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        lua_text = (repo_root / "mudlet" / "dod_bot_bridge.lua").read_text(encoding="utf-8")
        self.assertIn("disconnectBridge", lua_text)
        self.assertIn("^#botdisconnect$", lua_text)
        self.assertIn("^#botstop$", lua_text)

        start_bat = (repo_root / "Start_Bot.bat").read_text(encoding="utf-8")
        stop_bat = (repo_root / "Stop_Bot.bat").read_text(encoding="utf-8")
        self.assertIn("--start-brain", start_bat)
        self.assertIn("--stop-brain", stop_bat)

        gi = (repo_root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("dod_local_credentials.json", gi)
        self.assertIn("dod_brain.pid.json", gi)
        self.assertIn(".env", gi)

        env_ex = parse_env_file(repo_root / ".env.example")
        self.assertEqual(env_ex.get("DOD_BRIDGE_TOKEN"), "")
        self.assertEqual(env_ex.get("DOD_DB_PATH"), "dod_master.db")

        # Omitted or empty DOD_BRIDGE_TOKEN must resolve cleanly without auth required;
        # deliberately configured DOD_BRIDGE_TOKEN must enable auth_required=True.
        with tempfile.TemporaryDirectory() as td:
            no_env_cfg = BotConfig(env_file=str(Path(td) / "missing.env"), profiles_path=str(Path(td) / "dod_profiles.json"))
            b_omitted = resolve_bridge_config(no_env_cfg, env={})
            self.assertEqual(b_omitted["bridge_token"], "")
            self.assertFalse(b_omitted["auth_required"])

            b_empty = resolve_bridge_config(no_env_cfg, env={"DOD_BRIDGE_TOKEN": ""})
            self.assertEqual(b_empty["bridge_token"], "")
            self.assertFalse(b_empty["auth_required"])

            b_set = resolve_bridge_config(no_env_cfg, env={"DOD_BRIDGE_TOKEN": "deliberate-tok"})
            self.assertEqual(b_set["bridge_token"], "deliberate-tok")
            self.assertTrue(b_set["auth_required"])


if __name__ == "__main__":
    unittest.main()
