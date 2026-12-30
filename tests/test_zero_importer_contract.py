"""Contract tests: runtime consumes pre-populated DBs and contains no source importers."""
from __future__ import annotations
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "dod_bot_pkg"
FORBIDDEN_MODULES = {
    "cartobot_importer.py", "egg_importer.py", "repository_knowledge.py",
    "db_import_verify.py",
}
FORBIDDEN_FUNCTIONS = {
    "import_slist_capture", "import_cartobot_web_snapshot",
    "import_riddles_from_file", "import_riddles_file_to_db",
    "extract_db_archive_safely", "consolidate_staged_wal_snapshot",
    "seed_gear_source", "seed_player_knowledge", "seed_empirical_log_knowledge",
    "seed_cartobot_knowledge", "seed_player_claims", "seed_empirical_knowledge",
}
FORBIDDEN_IMPORTS = {"dod_bot_pkg.egg_importer", "dod_bot_pkg.cartobot_importer", "dod_bot_pkg.repository_knowledge"}

class ZeroImporterContractTests(unittest.TestCase):
    def test_no_importer_modules_remain(self) -> None:
        found = sorted(p.name for p in PACKAGE.rglob("*.py") if p.name in FORBIDDEN_MODULES)
        self.assertEqual(found, [])
        scripts = ROOT / "scripts"
        if scripts.exists():
            forbidden = [p.name for p in scripts.rglob("*.py") if "importer" in p.name or p.name.startswith("ingest_repository") or p.name.startswith("build_unified_knowledge")]
            self.assertEqual(forbidden, [])

    def test_no_importer_or_seed_apis_or_deleted_module_imports(self) -> None:
        violations = []
        for path in PACKAGE.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in FORBIDDEN_FUNCTIONS:
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno}:{node.name}")
                if isinstance(node, ast.ImportFrom) and node.module in FORBIDDEN_IMPORTS:
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno}:from {node.module}")
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name in FORBIDDEN_IMPORTS:
                            violations.append(f"{path.relative_to(ROOT)}:{node.lineno}:import {alias.name}")
        self.assertEqual(violations, [])

    def test_only_explicit_local_default_initializers_remain(self) -> None:
        # These are built-in bot defaults and simulation fixtures, not external
        # corpus/database importers. Keep them to preserve runtime behavior.
        allowed_local_initializers = {
            "_seed_food_items",
            "_seed_process_lessons",
            "seed_default_fix_rules",
            "seed_world_to_brain",
            "_seed_world_graph_into_brain",
            "seed_defaults",
            "seed_unverified_supplies",
        }
        violations = []
        for path in PACKAGE.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name.startswith("seed_") or node.name.startswith("_seed_"):
                        if node.name not in allowed_local_initializers:
                            violations.append(f"{path.relative_to(ROOT)}:{node.lineno}:{node.name}")
        self.assertEqual(violations, [])

    def test_botbrain_retains_live_game_crawler_without_external_importers(self) -> None:
        brain = (PACKAGE / "brain.py").read_text(encoding="utf-8")
        self.assertIn("from dod_bot_pkg.crawler import MasterCrawler", brain)
        self.assertIn("self.crawler = MasterCrawler(", brain)
        self.assertNotIn("CartobotSyncManager", brain)
        self.assertNotIn("import_cartobot_web_snapshot", brain)

    def test_live_crawler_retains_help_quest_and_world_index_finalization(self) -> None:
        crawler = (PACKAGE / "crawler.py").read_text(encoding="utf-8")
        self.assertIn("self.quest_catalog.scan_help_topics()", crawler)
        self.assertIn("self.knowledge.extract_from_all_help_topics()", crawler)
        self.assertIn("self.world_intel.index_all_help_topics(incremental=True)", crawler)
        self.assertIn("self.world_intel.ingest_structured_tables()", crawler)
        self.assertIn("self.quest_catalog.write_quest_report(self.quest_report_path)", crawler)
        self.assertGreaterEqual(
            crawler.count("self.world_intel.index_all_help_topics(incremental=True)"), 2
        )
        self.assertGreaterEqual(crawler.count("self.quest_catalog.scan_help_topics()"), 2)

    def test_startup_has_no_knowledge_capture_or_class_slist_preload(self) -> None:
        brain = (PACKAGE / "brain.py").read_text(encoding="utf-8")
        self.assertNotIn("_startup_minimal_knowledge", brain)
        self.assertNotIn("sync_slist_for_character(", brain)
        self.assertNotIn("sync_character_slist(", brain)
        self.assertIn("auto_seed=False", brain)

    def test_no_google_drive_database_importer_surface_remains(self) -> None:
        forbidden = (
            ROOT / "src/components/GoogleDriveDbImporter.tsx",
            ROOT / "src/lib/driveImport.ts",
            ROOT / "src/lib/driveImport.test.ts",
            ROOT / "src/lib/driveAuth.ts",
        )
        self.assertEqual([str(p.relative_to(ROOT)) for p in forbidden if p.exists()], [])

    def test_cartobot_web_module_has_no_network_or_snapshot_importer(self) -> None:
        path = PACKAGE / "cartobot_web.py"
        source = path.read_text(encoding="utf-8")
        for forbidden in ("urllib.request", "urlopen", "CartobotSyncManager", "import_cartobot_web_snapshot", "HTMLParser"):
            self.assertNotIn(forbidden, source)

if __name__ == "__main__":
    unittest.main()
