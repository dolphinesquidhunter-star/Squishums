#!/usr/bin/env python3
"""Validate the Issue #2 criterion ledger structure and its acceptance gate.

This validates documentation structure and internal references only. It does not
execute Botbrain, inspect a database, or substantiate any functional criterion.
"""
from __future__ import annotations
import argparse
import re
import sys
from pathlib import Path

EXPECTED_IDS = (
    [f"ISSUE2-AC-{i:03d}" for i in range(1, 7)]
    + [f"AUDIT-AC-{i:03d}" for i in range(1, 6)]
    + [f"INGESTION-AC-{i:03d}" for i in range(1, 5)]
    + [f"RUNTIME-AC-{i:03d}" for i in range(1, 7)]
)
REQUIRED_FIELDS = (
    "**Verbatim requirement",
    "**Status:**",
    "**Expected outcome:**",
    "**Evidence required:**",
    "**Evidence artifact path / durable reference:**",
    "**Exact source files / records / assets:**",
    "**Reproduction procedure:**",
    "**Current observed result:**",
    "**Actual unedited output / exit code:**",
    "**Missing evidence:**",
    "**Assessment timestamp/version:**",
    "**Reviewer explanation:**",
)

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    root = args.root.resolve()
    ledger_path = root / "project_knowledge/ISSUE_2_CRITERION_EVIDENCE_LEDGER.md"
    standard_path = root / "project_knowledge/ACCEPTANCE_EVIDENCE_STANDARD.md"
    register_path = root / "project_knowledge/INDEPENDENT_WORKSTREAM_REGISTER.md"
    for path in (ledger_path, standard_path, register_path):
        if not path.is_file():
            print(f"FAIL missing document: {path.relative_to(root)}")
            return 2
    ledger = ledger_path.read_text(encoding="utf-8")
    standard = standard_path.read_text(encoding="utf-8")
    register = register_path.read_text(encoding="utf-8")
    headings = re.findall(r"^### ((?:ISSUE2|AUDIT|INGESTION|RUNTIME)-AC-\d{3}) — ", ledger, re.M)
    duplicates = sorted({x for x in headings if headings.count(x) > 1})
    missing = sorted(set(EXPECTED_IDS) - set(headings))
    unexpected = sorted(set(headings) - set(EXPECTED_IDS))
    assert not duplicates, f"duplicate criterion IDs: {duplicates}"
    assert not missing, f"missing criterion IDs: {missing}"
    assert not unexpected, f"unexpected criterion IDs: {unexpected}"
    assert len(headings) == len(EXPECTED_IDS) == 21, f"expected 21 criterion headings, found {len(headings)}"
    for i, criterion_id in enumerate(headings):
        start = ledger.index(f"### {criterion_id} — ")
        next_match = re.search(r"^### (?:ISSUE2|AUDIT|INGESTION|RUNTIME)-AC-\d{3} — ", ledger[start + 5:], re.M)
        end = start + 5 + next_match.start() if next_match else ledger.find("\n## Global gate decision", start)
        section = ledger[start:end if end >= 0 else len(ledger)]
        absent = [field for field in REQUIRED_FIELDS if field not in section]
        assert not absent, f"{criterion_id} missing required fields: {absent}"
        duplicates = [field for field in REQUIRED_FIELDS if section.count(field) != 1]
        assert not duplicates, f"{criterion_id} has duplicate required fields: {duplicates}"
        assert "**Status:** **BLOCKED**." in section, f"{criterion_id} is not explicitly BLOCKED"
    original_requirements = [
        "A reproducible source inventory and line/record coverage report exists, with hashes and explicit exclusions.",
        "Every useful claim has exact provenance, confidence/evidence class, and a documented runtime/help consumer or reason it is not used.",
        "End-to-end replay exercises real Botbrain decision paths with outbound actions safely intercepted; failures produce actionable traces and regression tests.",
        "Knowledge databases/help files are updated only with supported, deduplicated information and maintain rollback/provenance.",
        "Current test commands, results, commit SHA, offline progress percentages, unresolved gaps, and live status are recorded; no historical test result is presented as current.",
        "Completion is reported only when the defined offline criteria reach 100%; live verification remains its own evidence-based status.",
    ]
    for i, requirement in enumerate(original_requirements, 1):
        assert f'- **Verbatim requirement:** "{requirement}"' in ledger or f'- **Verbatim requirement (unchanged):** "{requirement}"' in ledger, f"original AC {i} wording changed"
    ac3_start = ledger.index("### ISSUE2-AC-003")
    ac3_end = ledger.index("### ISSUE2-AC-004")
    ac3 = ledger[ac3_start:ac3_end]
    assert "A live game response is **not required** for AC-003." in ac3, "AC-003 offline/live separation missing"
    assert "real offline Botbrain decision path" in ac3 and "CommandGate" in ac3, "AC-003 decision/gate trace missing"
    assert "Live verification is separate" in ledger[ledger.index("## Global gate decision"):] or "Live MUD connection" in ledger[ledger.index("## Global gate decision"):], "global live/offline distinction missing"
    assert re.search(r"\*\*Assessment timestamp \(UTC, canonical\):\*\* 2026-\d\d-\d\dT\d\d:\d\d:\d\dZ", ledger), "canonical UTC timestamp missing"
    assert "Supplementary local timestamp:" in ledger and "America/Detroit" in ledger, "supplementary local timezone missing"
    assert "a live game response is not required" in standard.lower(), "standard incorrectly requires live response for offline replay"
    assert "production CommandGate" in standard and "live-game behavior claims" in standard.lower(), "standard missing separate gate/live rules"
    assert "ISSUE_2_CRITERION_EVIDENCE_LEDGER.md" in register and "ACCEPTANCE_EVIDENCE_STANDARD.md" in register, "register links missing"
    for path in (ledger_path, standard_path, register_path):
        for target in re.findall(r"\]\((?!https?://)([^)#]+)(?:#[^)]+)?\)", path.read_text(encoding="utf-8")):
            assert (path.parent / target).resolve().is_file(), f"broken relative link in {path.name}: {target}"
    assert "OVERALL ACCEPTANCE GATE: BLOCKED" in ledger, "overall gate is not BLOCKED"
    print(f"PASS: {len(headings)} unique criterion IDs present (6 original + 5 AUDIT + 4 INGESTION + 6 RUNTIME)")
    print("PASS: all 21 criteria explicitly BLOCKED and include all 12 required record fields")
    print("PASS: six original Issue #2 requirement sentences preserved exactly")
    print("PASS: AC-003 requires offline Botbrain + CommandGate trace and explicitly does not require a live response")
    print("PASS: offline/live distinction, canonical UTC timestamp and America/Detroit supplementary timestamp present")
    print("PASS: standard/register relative links resolve; overall gate remains BLOCKED")
    print("SCOPE: documentation validation only; no DB, ingestion, runtime, progression, or live-game criterion is functionally verified")
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
