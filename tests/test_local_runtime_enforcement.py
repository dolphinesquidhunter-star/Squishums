"""Tests verifying local-only knowledge runtime enforcement and fail-closed DB guarantees."""
from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
MASTER_DB_PATH = ROOT_DIR / "dod_master.db"


class LocalRuntimeEnforcementTests(unittest.TestCase):
    def test_cartobot_sync_disabled_by_default(self) -> None:
        from dod_bot_pkg.config import BotConfig

        cfg = BotConfig()
        self.assertFalse(cfg.cartobot_sync_enabled)

    def test_brain_fails_closed_on_missing_or_corrupt_or_empty_db(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.config import BotConfig

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            missing_db = td_path / "does_not_exist.db"
            with self.assertRaises(FileNotFoundError):
                BotBrain(
                    BotConfig(db_path=str(missing_db)),
                    simulation_isolated=True,
                    require_existing_db=True,
                )

            corrupt_db = td_path / "corrupt.db"
            corrupt_db.write_bytes(b"not a valid sqlite database bytes")
            with self.assertRaises(sqlite3.DatabaseError):
                BotBrain(
                    BotConfig(db_path=str(corrupt_db)),
                    simulation_isolated=True,
                    require_existing_db=True,
                    verify_db_integrity=True,
                )

            empty_db = td_path / "empty.db"
            empty_db.touch()
            brain = BotBrain(
                BotConfig(db_path=str(empty_db)),
                simulation_isolated=True,
                require_existing_db=True,
                verify_db_integrity=True,
                require_populated_knowledge=True,
            )
            try:
                with self.assertRaises(RuntimeError):
                    brain.verify_local_runtime_db(fail_if_unpopulated=True)

                # Autonomous startup gate must stay halted on unpopulated DB
                brain._sim_transport_send = lambda *_a, **_kw: None
                brain.kill_switch_active = False
                brain.start_autonomous_if_ready()
                self.assertTrue(brain.kill_switch_active)
                self.assertIn("incomplete", brain.panel_alert.lower())
            finally:
                brain.db.close()

    def test_brain_fails_if_required_table_missing_in_schema_check(self) -> None:
        from dod_bot_pkg.db import BotDatabase

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "broken_schema.db"
            db = BotDatabase(db_path)
            try:
                db.conn.execute("DROP TABLE cartobot_rooms")
                db.conn.commit()
                rep = db.verify_schema_and_integrity()
                self.assertFalse(rep["ok"])
                self.assertIn("cartobot_rooms", rep["missing_tables"])
            finally:
                db.close()

    def test_cli_require_populated_db_exits_nonzero_on_empty_or_missing_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty_db = Path(td) / "empty.db"
            empty_db.touch()
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "dod_bot_pkg.brain",
                    "--db",
                    str(empty_db),
                    "--require-populated-db",
                ],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("not populated", (proc.stderr + proc.stdout).lower())

    def test_assimilate_warns_deprecated_and_never_runs_cartobot_web_sync(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.config import BotConfig

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "runtime.db"
            brain = BotBrain(
                BotConfig(db_path=str(db_path)),
                simulation_isolated=True,
            )
            try:
                self.assertFalse(brain.cartobot_sync.config.enabled)
                with patch.object(
                    brain.cartobot_sync, "sync_if_due", side_effect=AssertionError("Must not poll remote web sync")
                ):
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        brain.assimilate_repository_knowledge()
                self.assertTrue(
                    any(issubclass(w.category, DeprecationWarning) for w in caught),
                    "Expected DeprecationWarning when calling assimilate_repository_knowledge()",
                )
                self.assertEqual(
                    (brain.cartobot_web_sync_summary or {}).get("reason"),
                    "local_only_runtime_disabled",
                )
            finally:
                brain.db.close()

    def test_startup_skips_player_seeding_and_runtime_imports_when_db_populated(self) -> None:
        from dod_bot_pkg.brain import BotBrain
        from dod_bot_pkg.config import BotConfig

        self.assertTrue(MASTER_DB_PATH.is_file(), f"Missing standalone master DB at {MASTER_DB_PATH}")
        with tempfile.TemporaryDirectory() as td:
            copy_db = Path(td) / "dod_master_copy.db"
            shutil.copy2(MASTER_DB_PATH, copy_db)

            with (
                patch("dod_bot_pkg.brain.seed_player_knowledge", side_effect=AssertionError("Must not reseed populated DB")),
                patch("dod_bot_pkg.egg_importer.import_egg_knowledge", side_effect=AssertionError("Must not import egg at startup")),
                patch("dod_bot_pkg.cartobot_importer.import_cartobot_bundle", side_effect=AssertionError("Must not import bundle at startup")),
                patch("dod_bot_pkg.skills.import_slist_capture", side_effect=AssertionError("Must not import slist at startup")),
            ):
                brain = BotBrain(
                    BotConfig(db_path=str(copy_db)),
                    simulation_isolated=True,
                    require_existing_db=True,
                    verify_db_integrity=True,
                    require_populated_knowledge=True,
                )
                try:
                    self.assertTrue((brain.knowledge_seed_summary or {}).get("skipped_existing"))
                    self.assertTrue((brain.startup_knowledge_summary or {}).get("ready"))
                    ver = brain.verify_local_runtime_db(fail_if_unpopulated=True)
                    self.assertTrue(ver["ok"])
                    self.assertFalse(ver["cartobot_sync_enabled"])

                    # Prove runtime consumers query local DB directly
                    class_skills = brain.db.get_unlocked_skills("Mage", 100)
                    self.assertGreater(len(class_skills), 20)
                    search_hits = brain.knowledge_repo.search("Hobgoblin", domain="quests")
                    self.assertGreater(len(search_hits), 0)
                    general_hits = brain.knowledge_repo.search("quest")
                    self.assertGreater(len(general_hits), 0)
                    help_body = brain.db.get_help_topic_body("QUESTS")
                    self.assertIsNotNone(help_body)
                    ctx = brain.planner.get_knowledge_guided_priorities(
                        player_state={"level": 10, "class_name": "Mage", "room_area": "Myrlith"},
                    )
                    self.assertIsInstance(ctx, dict)
                    self.assertIn("knowledge_context", ctx)
                finally:
                    brain.db.close()


if __name__ == "__main__":
    unittest.main()
