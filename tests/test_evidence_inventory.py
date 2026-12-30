from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.build_evidence_inventory import (
    _calculate_disposition_metrics,
    _unit_metadata,
    build_inventory,
    is_evidence_path,
)


class EvidenceInventoryTests(unittest.TestCase):
    def test_evidence_scope_includes_known_sources_and_excludes_runtime_code(self) -> None:
        self.assertTrue(is_evidence_path("egg.txt"))  # legacy path compatibility
        self.assertTrue(is_evidence_path("knowledge/sources/egg.txt"))
        self.assertTrue(is_evidence_path("knowledge/sources/gameplay_log_2026-12-20.txt"))
        self.assertTrue(is_evidence_path("reports/hydrogen_audit.md"))
        self.assertTrue(is_evidence_path("cartobot/dodbot.py"))
        self.assertTrue(is_evidence_path("project_knowledge/GAMEPLAY_LOG_FINDINGS.md"))
        self.assertTrue(is_evidence_path("knowledge/cartobot/site-capture/2026-12-28/data/vnums.jsonl"))
        self.assertFalse(is_evidence_path("dod_bot_pkg/brain.py"))
        self.assertFalse(is_evidence_path("tests/test_replay_and_simulation.py"))
        self.assertFalse(is_evidence_path("project_knowledge/EVIDENCE_DISPOSITIONS.md"))
        self.assertFalse(is_evidence_path("project_knowledge/EVIDENCE_DISPOSITIONS.jsonl"))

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
            (root / "egg.txt").write_text("line1\nline2\n", encoding="utf-8")
            (root / "dod_master.db").write_bytes(b"sqlite")
            inv = build_inventory(root)
        self.assertEqual(inv["discovery_method"], "deterministic_filesystem_walk")
        self.assertEqual(inv["summary"]["file_count"], 1)
        self.assertEqual(inv["files"][0]["unit_count"], 2)


if __name__ == "__main__":
    unittest.main()
