from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.build_evidence_inventory import _unit_metadata, is_evidence_path


class EvidenceInventoryTests(unittest.TestCase):
    def test_evidence_scope_includes_known_sources_and_excludes_runtime_code(self) -> None:
        self.assertTrue(is_evidence_path("egg.txt"))
        self.assertTrue(is_evidence_path("cartobot/dodbot.py"))
        self.assertTrue(is_evidence_path("project_knowledge/GAMEPLAY_LOG_FINDINGS.md"))
        self.assertTrue(is_evidence_path("knowledge/cartobot/site-capture/2026-12-28/data/vnums.jsonl"))
        self.assertFalse(is_evidence_path("dod_bot_pkg/brain.py"))
        self.assertFalse(is_evidence_path("tests/test_replay_and_simulation.py"))

    def test_jsonl_counts_nonblank_records_and_reports_malformed_records(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sample.jsonl"
            raw = b'{"ok": 1}\n\nnot-json\n{"ok": 2}\n'
            path.write_bytes(raw)
            meta = _unit_metadata(path, raw)
        self.assertEqual(meta["unit_kind"], "jsonl_record")
        self.assertEqual(meta["unit_count"], 3)
        self.assertEqual(meta["parse_failures"], 1)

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
        self.assertEqual([item["name"] for item in meta["archive_members"]], ["folder/a.txt", "b.txt"])


if __name__ == "__main__":
    unittest.main()
