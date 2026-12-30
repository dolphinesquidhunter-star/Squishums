"""Unit tests for fail-closed, evidence-backed Issue #2 criterion status validation."""
from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from scripts.validate_issue2_criterion_ledger import validate_criterion_status

def criterion_section(status: str, evidence_path: str, missing: str = "None.") -> str:
    q = chr(96)
    return "\n".join([
        "- **Status:** **" + status + "**.",
        "- **Evidence artifact path / durable reference:** " + q + evidence_path + q,
        "- **Current observed result:** Exact-revision command completed successfully.",
        "- **Actual unedited output / exit code:** PASS; exit code 0.",
        "- **Reproduction procedure:** Run the documented command from the pinned checkout.",
        "- **Assessment timestamp/version:** 2026-12-30T20:00:00Z; commit " + q + "abc123" + q + ".",
        "- **Reviewer explanation:** The attached output and manifest satisfy the stated expected outcome.",
        "- **Missing evidence:** " + missing,
    ])

class CriterionStatusValidationTests(unittest.TestCase):
    def test_blocked_criterion_needs_no_pass_packet(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            section = criterion_section("BLOCKED", "missing/packet.json", "Raw output is not attached.")
            self.assertEqual(validate_criterion_status(section, "ISSUE2-AC-001", Path(directory)), "BLOCKED")

    def test_pass_requires_existing_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            section = criterion_section("PASS", "evidence/packet.json")
            with self.assertRaisesRegex(AssertionError, "does not exist"):
                validate_criterion_status(section, "ISSUE2-AC-001", Path(directory))

    def test_pass_requires_complete_evidence_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "evidence/packet.json"
            artifact.parent.mkdir()
            artifact.write_text("{}", encoding="utf-8")
            section = criterion_section("PASS", "evidence/packet.json").replace(
                "Exact-revision command completed successfully.",
                "Historical result only; no current output is attached.",
            )
            with self.assertRaisesRegex(AssertionError, "incomplete evidence field"):
                validate_criterion_status(section, "ISSUE2-AC-001", root)

    def test_pass_accepts_complete_packet_and_zero_missing_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "evidence/packet.json"
            artifact.parent.mkdir()
            artifact.write_text("{\"result\":\"PASS\"}", encoding="utf-8")
            section = criterion_section("PASS", "evidence/packet.json")
            self.assertEqual(validate_criterion_status(section, "ISSUE2-AC-001", root), "PASS")

if __name__ == "__main__":
    unittest.main()
