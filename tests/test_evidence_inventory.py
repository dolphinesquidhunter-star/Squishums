from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from dod_bot_pkg.egg_importer import DEFAULT_EGG_PATH, resolve_egg_path
from scripts.build_evidence_inventory import (
    _calculate_disposition_metrics,
    _unit_metadata,
    build_inventory,
    is_evidence_path,
)


class EvidenceInventoryTests(unittest.TestCase):
    def test_evidence_scope_includes_known_sources_and_excludes_runtime_code(self) -> None:
        self.assertFalse(is_evidence_path("egg.txt"))
        self.assertFalse(is_evidence_path("areas.txt"))
        self.assertFalse(is_evidence_path("GPTR2.txt"))
        self.assertFalse(is_evidence_path("GPT3.txt"))
        self.assertFalse(is_evidence_path("GPTR.txt"))
        self.assertFalse(is_evidence_path("2026-12-20#23-05-18.txt"))
        self.assertFalse(is_evidence_path("LL.txt"))
        self.assertFalse(is_evidence_path("kzi.txt"))
        self.assertFalse(is_evidence_path("SQUISHUMS_GAMEPLAY_ACCEPTANCE_TESTS.md"))
        self.assertFalse(is_evidence_path("Squishums_Hydrogen_Numbered_Audit_Report.md"))
        self.assertTrue(is_evidence_path("knowledge/sources/egg.txt"))
        self.assertTrue(is_evidence_path("knowledge/sources/gameplay_log_2026-12-20.txt"))
        self.assertTrue(is_evidence_path("knowledge/sources/areas.txt"))
        self.assertTrue(is_evidence_path("knowledge/sources/gptr2.txt"))
        self.assertTrue(is_evidence_path("reports/hydrogen_audit.md"))
        self.assertTrue(is_evidence_path("cartobot/dodbot.py"))
        self.assertTrue(is_evidence_path("project_knowledge/GAMEPLAY_LOG_FINDINGS.md"))
        self.assertTrue(is_evidence_path("knowledge/cartobot/site-capture/2026-12-28/data/vnums.jsonl"))
        self.assertFalse(is_evidence_path("dod_bot_pkg/brain.py"))
        self.assertFalse(is_evidence_path("tests/test_replay_and_simulation.py"))
        self.assertFalse(is_evidence_path("project_knowledge/EVIDENCE_DISPOSITIONS.md"))
        self.assertFalse(is_evidence_path("project_knowledge/EVIDENCE_DISPOSITIONS.jsonl"))

    def test_move_manifest_resolves_every_moved_file_and_preserves_git_blob_content(self) -> None:
        root = Path(__file__).resolve().parent.parent
        manifest = json.loads((root / "docs" / "file_moves.json").read_text(encoding="utf-8"))
        moves = manifest["moves"]
        self.assertGreaterEqual(len(moves), 10)
        self.assertEqual(len({item["old_path"] for item in moves}), len(moves))
        self.assertEqual(len({item["new_path"] for item in moves}), len(moves))
        for item in moves:
            old_path = root / item["old_path"]
            new_path = root / item["new_path"]
            self.assertFalse(old_path.exists(), item["old_path"])
            self.assertTrue(new_path.is_file(), item["new_path"])
            raw = new_path.read_bytes()
            git_blob = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()
            self.assertEqual(git_blob, item["blob_sha"], item["new_path"])

    def test_default_egg_import_path_resolves_to_canonical_source(self) -> None:
        expected = Path(__file__).resolve().parent.parent / "knowledge" / "sources" / "egg.txt"
        self.assertEqual(DEFAULT_EGG_PATH, expected)
        self.assertEqual(resolve_egg_path(), expected)
        self.assertTrue(expected.is_file())

    def test_missing_canonical_egg_does_not_fall_back_to_cwd_legacy_file(self) -> None:
        missing_canonical = Path("/definitely/missing/knowledge/sources/egg.txt")
        with patch("dod_bot_pkg.egg_importer.DEFAULT_EGG_PATH", missing_canonical):
            with patch(
                "pathlib.Path.exists",
                autospec=True,
                side_effect=lambda path: path == Path("egg.txt"),
            ):
                self.assertEqual(resolve_egg_path(), missing_canonical)

    def test_jsonl_counts_nonblank_records_and_reports_malformed_records(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sample.jsonl"
            raw = b'{"ok": 1}\n\nnot-json\n{"ok": 2}\n'
            path.write_bytes(raw)
            meta = _unit_metadata(path, raw)
        self.assertEqual(meta["unit_kind"], "jsonl_record")
        self.assertEqual(meta["unit_count"], 3)
        self.assertEqual(meta["parse_failures"], 1)

    def test_disposition_ranges_calculate_separate_source_and_functional_coverage(self) -> None:
        entries = [
            {"path": "log.txt", "unit_count": 3, "unit_kind": "line", "sha256": "source-hash"}
        ]
        external = [
            {"source_id": "issue-thread", "unit_count": 2, "unit_kind": "discussion_item"}
        ]
        records = [
            {
                "path": "log.txt",
                "source_sha256": "source-hash",
                "unit_kind": "line",
                "start_unit": 1,
                "end_unit": 1,
                "disposition": "useful",
                "functional_status": "offline_verified",
                "consumer": "StreamParser",
                "runtime_path": "source -> parser -> BotBrain",
                "provenance": "log.txt:1",
                "verification": ["test_replay_case"],
            },
            {
                "path": "log.txt",
                "source_sha256": "source-hash",
                "unit_kind": "line",
                "start_unit": 2,
                "end_unit": 3,
                "disposition": "duplicate",
                "reason": "Exact duplicate of the canonical source record at log.txt:1",
            },
            {
                "source_id": "issue-thread",
                "unit_kind": "discussion_item",
                "start_unit": 1,
                "end_unit": 2,
                "disposition": "irrelevant_with_reason",
                "reason": "Discussion metadata already captured by the canonical issue body.",
            },
        ]
        metrics = _calculate_disposition_metrics(entries, external, records)
        self.assertEqual(metrics["accounted_units"], 5)
        self.assertEqual(metrics["total_units"], 5)
        self.assertEqual(metrics["source_accounting_percent"], 100.0)
        self.assertEqual(metrics["useful_evidence_units_dispositioned"], 1)
        self.assertEqual(metrics["functionally_integrated_units"], 1)
        self.assertEqual(metrics["functional_integration_percent"], 100.0)
        self.assertEqual(metrics["live_verification_percent"], 0.0)
        self.assertEqual(metrics["live_verified_units"], 0)

    def test_functional_percentage_is_withheld_until_source_accounting_is_complete(self) -> None:
        entries = [
            {"path": "log.txt", "unit_count": 3, "unit_kind": "line", "sha256": "source-hash"}
        ]
        metrics = _calculate_disposition_metrics(
            entries,
            [],
            [
                {
                    "path": "log.txt",
                    "source_sha256": "source-hash",
                    "unit_kind": "line",
                    "start_unit": 1,
                    "end_unit": 1,
                    "disposition": "useful",
                    "functional_status": "offline_verified",
                    "consumer": "StreamParser",
                    "runtime_path": "source -> parser -> BotBrain",
                    "provenance": "log.txt:1",
                    "verification": ["test_replay_case"],
                }
            ],
        )
        self.assertEqual(metrics["source_accounting_percent"], 33.33)
        self.assertIsNone(metrics["functional_integration_percent"])

    def test_live_verification_is_reported_separately(self) -> None:
        entry = {"path": "log.txt", "unit_count": 1, "unit_kind": "line", "sha256": "source-hash"}
        metrics = _calculate_disposition_metrics(
            [entry],
            [],
            [
                {
                    "path": "log.txt",
                    "source_sha256": "source-hash",
                    "unit_kind": "line",
                    "start_unit": 1,
                    "end_unit": 1,
                    "disposition": "useful",
                    "functional_status": "offline_verified",
                    "consumer": "StreamParser",
                    "runtime_path": "source -> parser -> BotBrain",
                    "provenance": "log.txt:1",
                    "verification": ["test_replay_case"],
                    "live_status": "live_verified",
                    "live_verification": ["authorized_live_check"],
                }
            ],
        )
        self.assertEqual(metrics["functional_integration_percent"], 100.0)
        self.assertEqual(metrics["live_verification_percent"], 100.0)

    def test_live_verified_disposition_requires_explicit_live_reference(self) -> None:
        entry = {"path": "log.txt", "unit_count": 1, "unit_kind": "line", "sha256": "source-hash"}
        with self.assertRaisesRegex(ValueError, "live_verification references"):
            _calculate_disposition_metrics(
                [entry],
                [],
                [
                    {
                        "path": "log.txt",
                        "source_sha256": "source-hash",
                        "unit_kind": "line",
                        "start_unit": 1,
                        "end_unit": 1,
                        "disposition": "useful",
                        "live_status": "live_verified",
                    }
                ],
            )

    def test_disposition_ranges_reject_overlap_and_stale_source_hash(self) -> None:
        entry = {"path": "log.txt", "unit_count": 2, "unit_kind": "line", "sha256": "current"}
        base = {
            "path": "log.txt",
            "source_sha256": "current",
            "unit_kind": "line",
            "start_unit": 1,
            "end_unit": 1,
            "disposition": "useful",
        }
        with self.assertRaisesRegex(ValueError, "overlaps"):
            _calculate_disposition_metrics([entry], [], [base, {**base}])
        with self.assertRaisesRegex(ValueError, "stale or missing"):
            _calculate_disposition_metrics([entry], [], [{**base, "source_sha256": "old"}])

    def test_zip_counts_files_not_directory_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sample.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("folder/", "")
                archive.writestr("folder/a.txt", "one")
                archive.writestr("b.txt", "two")
            meta = _unit_metadata(path, path.read_bytes())
        self.assertEqual(meta["unit_kind"], "archive_member")
        self.assertEqual(meta["unit_count"], 2)
        self.assertEqual(
            [item["name"] for item in meta["archive_members"]], ["folder/a.txt", "b.txt"]
        )

    def test_workspace_filesystem_walk_without_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "knowledge" / "sources"
            source.mkdir(parents=True)
            (source / "egg.txt").write_text("line1\nline2\n", encoding="utf-8")
            (root / "dod_master.db").write_bytes(b"sqlite")
            inv = build_inventory(root)
        self.assertEqual(inv["discovery_method"], "deterministic_filesystem_walk")
        self.assertEqual(inv["summary"]["file_count"], 1)
        self.assertEqual(inv["files"][0]["unit_count"], 2)


if __name__ == "__main__":
    unittest.main()
