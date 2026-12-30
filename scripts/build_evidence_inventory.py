#!/usr/bin/env python3
"""Build a reproducible inventory & accounting ledger of Squishums evidence sources.

Enumerates workspace source artifacts (via `git ls-files` when `.git` is present, or a
deterministic repository walk excluding node_modules/dist/build/cache/DB/generated
artifacts), reconciles external discussion/audit/Cartobot sources, and validates
non-overlapping disposition accounting metrics separately from offline integration and
live verification metrics.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import zipfile
from pathlib import Path
from typing import Any

ROOT_FILES = {
    "GPT3.txt",
    "GPTR.txt",
    "GPTR2.txt",
    "2026-12-20#23-05-18.txt",
    "LL.txt",
    "kzi.txt",
    "egg.txt",
    "areas.txt",
    "README.md",
    "cartobot-src (1).zip",
    "SQUISHUMS_GAMEPLAY_ACCEPTANCE_TESTS.md",
    "Squishums_Hydrogen_Numbered_Audit_Report.md",
}

SOURCE_DIRS = (
    "docs/",
    "project_knowledge/",
    "public/assets/aistudio/",
    "cartobot/",
    "knowledge/sources/",
    "knowledge/cartobot/site-capture/2026-12-28/",
    "reports/",
)

TEXT_SUFFIXES = {".txt", ".md", ".py", ".dot", ".svg", ".sh", ".yml", ".yaml"}
STRUCTURED_SUFFIXES = {".json", ".jsonl"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}

EXPECTED_BUT_NOT_TRACKED = (
    "cartobot-src (3).zip",
    "dod_local_credentials.json",
    "dod_master.db",
)

EXCLUDED_WALK_DIRS = frozenset(
    {
        ".git",
        ".aistudio",
        "node_modules",
        "dist",
        "__pycache__",
        ".pytest_cache",
        ".venv",
    }
)


def is_evidence_path(path: str) -> bool:
    if path in {
        "project_knowledge/EVIDENCE_DISPOSITIONS.md",
        "project_knowledge/EVIDENCE_DISPOSITIONS.jsonl",
    }:
        return False
    return path in ROOT_FILES or path.startswith(SOURCE_DIRS)


def _discover_repo_files(root: Path) -> tuple[list[str], str, str, str]:
    git_dir = root / ".git"
    if git_dir.exists():
        try:
            tracked = [
                p
                for p in subprocess.check_output(
                    ["git", "-C", str(root), "ls-files", "-z"], text=True
                ).split("\0")
                if p
            ]
            branch = subprocess.check_output(
                ["git", "-C", str(root), "branch", "--show-current"], text=True
            ).strip()
            commit = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
            ).strip()
            return sorted(tracked), branch, commit, "git_ls_files"
        except Exception:
            pass

    discovered: list[str] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in EXCLUDED_WALK_DIRS for part in rel_parts):
            continue
        rel = p.relative_to(root).as_posix()
        if rel.endswith((".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm")):
            continue
        if rel.startswith("ISSUE_2_"):
            continue
        discovered.append(rel)
    return sorted(discovered), "workspace", "unpinned_no_git_dir", "deterministic_filesystem_walk"


def _unit_metadata(path: Path, raw: bytes) -> dict[str, Any]:
    suffix = path.suffix.lower()
    result: dict[str, Any] = {
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "unit_kind": "asset",
        "unit_count": 1,
        "parse_failures": 0,
    }
    if suffix == ".jsonl":
        result["unit_kind"] = "jsonl_record"
        records = [line for line in raw.decode("utf-8-sig").splitlines() if line.strip()]
        result["unit_count"] = len(records)
        failures = 0
        for line in records:
            try:
                json.loads(line)
            except json.JSONDecodeError:
                failures += 1
        result["parse_failures"] = failures
    elif suffix == ".json":
        result["unit_kind"] = "json_document"
        try:
            json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            result["parse_failures"] = 1
    elif suffix == ".zip":
        result["unit_kind"] = "archive_member"
        try:
            with zipfile.ZipFile(path) as archive:
                members = [item for item in archive.infolist() if not item.is_dir()]
                result["unit_count"] = len(members)
                result["archive_members"] = [
                    {
                        "name": item.filename,
                        "size_bytes": item.file_size,
                        "crc32": f"{item.CRC:08x}",
                    }
                    for item in members
                ]
        except (OSError, zipfile.BadZipFile) as exc:
            result["parse_failures"] = 1
            result["archive_error"] = str(exc)
    elif suffix in TEXT_SUFFIXES:
        text = raw.decode("utf-8-sig", errors="replace")
        result["unit_kind"] = "line"
        result["unit_count"] = len(text.splitlines())
        result["decode_replacements"] = text.count("\ufffd")
    elif suffix in IMAGE_SUFFIXES:
        result["unit_kind"] = "image_asset"
    return result


VALID_DISPOSITIONS = {
    "useful",
    "duplicate",
    "irrelevant_with_reason",
    "rejected_with_reason",
    "conflicting",
    "ambiguous",
    "parse_failure",
    "unresolved",
    "blocked",
}


def _calculate_disposition_metrics(
    entries: list[dict[str, Any]],
    external_sources: list[dict[str, Any]],
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    sources: dict[str, dict[str, Any]] = {str(item["path"]): item for item in entries}
    sources.update({str(item["source_id"]): item for item in external_sources})
    intervals: dict[str, list[tuple[int, int]]] = {}
    accounted = 0
    useful = 0
    integrated = 0
    live_verified = 0
    unresolved = 0

    for index, record in enumerate(records, start=1):
        source_id = str(record.get("source_id") or record.get("path") or "")
        if source_id not in sources:
            raise ValueError(f"Disposition {index} references unknown source {source_id!r}")
        source = sources[source_id]
        start = int(record.get("start_unit", 0))
        end = int(record.get("end_unit", 0))
        unit_count = int(source["unit_count"])
        if unit_count == 0 and start == 0 and end == 0:
            continue
        if start < 1 or end < start or end > unit_count:
            raise ValueError(
                f"Disposition {index} has invalid range {start}-{end} for {source_id}"
            )
        disposition = str(record.get("disposition") or "")
        if disposition not in VALID_DISPOSITIONS:
            raise ValueError(f"Disposition {index} has invalid status {disposition!r}")
        if disposition != "useful" and not str(record.get("reason") or "").strip():
            raise ValueError(f"Disposition {index} needs a reason for {disposition}")
        if "path" in source and record.get("source_sha256") != source.get("sha256"):
            raise ValueError(
                f"Disposition {index} has stale or missing source_sha256 for {source_id}"
            )
        if record.get("unit_kind") != source.get("unit_kind"):
            raise ValueError(f"Disposition {index} has wrong unit_kind for {source_id}")

        spans = intervals.setdefault(source_id, [])
        for prior_start, prior_end in spans:
            if start <= prior_end and end >= prior_start:
                raise ValueError(
                    f"Disposition {index} overlaps {source_id} units {prior_start}-{prior_end}"
                )
        spans.append((start, end))
        span_count = end - start + 1
        accounted += span_count
        if disposition == "useful":
            useful += span_count
            functional_status = str(record.get("functional_status") or "pending")
            if functional_status not in {"pending", "integrated", "exercised", "offline_verified"}:
                raise ValueError(
                    f"Disposition {index} has invalid functional_status {functional_status!r}"
                )
            if functional_status == "offline_verified":
                required_fields = ("consumer", "runtime_path", "provenance")
                missing = [
                    name for name in required_fields if not str(record.get(name) or "").strip()
                ]
                if missing:
                    raise ValueError(
                        f"Disposition {index} needs {', '.join(missing)} for verified integration"
                    )
                if not record.get("verification"):
                    raise ValueError(
                        f"Disposition {index} needs verification references for verified integration"
                    )
                integrated += span_count
            live_status = str(record.get("live_status") or "not_attempted")
            if live_status not in {"not_attempted", "blocked", "live_verified"}:
                raise ValueError(f"Disposition {index} has invalid live_status {live_status!r}")
            if live_status == "live_verified":
                if not record.get("live_verification"):
                    raise ValueError(f"Disposition {index} needs live_verification references")
                live_verified += span_count
        elif disposition in {"conflicting", "ambiguous", "unresolved"}:
            unresolved += span_count

    total = sum(int(item["unit_count"]) for item in sources.values())
    unprocessed = total - accounted
    source_percent = round((accounted / total) * 100.0, 2) if total else 100.0
    denominator_complete = accounted == total and unresolved == 0
    functional_percent = (
        round((integrated / useful) * 100.0, 2)
        if denominator_complete and useful > 0
        else None
    )
    live_percent = (
        round((live_verified / useful) * 100.0, 2)
        if denominator_complete and useful > 0
        else None
    )
    return {
        "accounted_units": accounted,
        "total_units": total,
        "unprocessed_units": unprocessed,
        "source_accounting_percent": source_percent,
        "useful_evidence_units_dispositioned": useful,
        "functionally_integrated_units": integrated,
        "live_verified_units": live_verified,
        "live_verification_percent": live_percent,
        "unresolved_units": unresolved,
        "functional_integration_denominator_complete": denominator_complete,
        "functional_integration_percent": functional_percent,
        "note": (
            "Only non-overlapping ranges with a valid disposition count. Functional "
            "integration is withheld until every source unit is dispositioned and all "
            "conflicts/ambiguities are resolved."
        ),
    }


def _read_disposition_ledger(root: Path) -> tuple[Path, list[dict[str, Any]]]:
    ledger_path = root / "project_knowledge" / "EVIDENCE_DISPOSITIONS.jsonl"
    if not ledger_path.exists():
        return ledger_path, []
    records: list[dict[str, Any]] = []
    for line_number, line in enumerate(
        ledger_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid disposition JSON at line {line_number}: {exc}") from exc
        if not isinstance(value, dict):
            raise ValueError(f"Disposition line {line_number} must be a JSON object")
        records.append(value)
    return ledger_path, records


def build_inventory(root: Path) -> dict[str, Any]:
    tracked, branch, commit, discovery_method = _discover_repo_files(root)
    paths = sorted(p for p in tracked if p and is_evidence_path(p))
    entries: list[dict[str, Any]] = []
    for rel in paths:
        path = root / rel
        raw = path.read_bytes()
        category = (
            "gameplay_or_help_capture"
            if rel
            in {
                "knowledge/sources/gpt3.txt",
                "knowledge/sources/gptr.txt",
                "knowledge/sources/gptr2.txt",
                "knowledge/sources/gameplay_log_2026-12-20.txt",
                "knowledge/sources/ll.txt",
                "knowledge/sources/kzi.txt",
                "knowledge/sources/egg.txt",
            }
            else "cartobot_reference"
            if rel.startswith("cartobot/") or rel == "cartobot-src (1).zip"
            else "world_map_snapshot"
            if rel.startswith("knowledge/cartobot/site-capture/")
            else "project_context_or_verification"
        )
        entry = {"path": rel, "category": category, **_unit_metadata(path, raw)}
        entries.append(entry)

    tracked_units = sum(int(item["unit_count"]) for item in entries)
    external_sources = [
        {
            "source_id": "github_issue_2",
            "url": "https://github.com/dolphinesquidhunter-star/Squishums/issues/2",
            "unit_kind": "discussion_item",
            "unit_count": 3,
            "disposition": "UNPROCESSED",
            "note": "Issue body plus two comments; conversation evidence is not a tracked file.",
        },
        {
            "source_id": "github_pr_3",
            "url": "https://github.com/dolphinesquidhunter-star/Squishums/pull/3",
            "unit_kind": "review_artifact",
            "unit_count": 2,
            "disposition": "UNPROCESSED",
            "note": "PR description and patch; commit metadata is provenance, not an additional evidence unit.",
        },
        {
            "source_id": "github_pr_7",
            "url": "https://github.com/dolphinesquidhunter-star/Squishums/pull/7",
            "unit_kind": "review_artifact",
            "unit_count": 2,
            "disposition": "UNPROCESSED",
            "note": "PR #7 directional transcript classifier, evidence inventory framework, and audit reconciliation.",
        },
        {
            "source_id": "github_pr_8",
            "url": "https://github.com/dolphinesquidhunter-star/Squishums/pull/8",
            "unit_kind": "review_artifact",
            "unit_count": 2,
            "disposition": "UNPROCESSED",
            "note": "PR #8 archive FTS5 search, read-only SQL templates, room telemetry, and Brain/Mapper/Boss/Hunting wiring.",
        },
    ]
    external_units = sum(int(item["unit_count"]) for item in external_sources)
    total_units = tracked_units + external_units
    ledger_path, disposition_records = _read_disposition_ledger(root)
    disposition_metrics = _calculate_disposition_metrics(
        entries, external_sources, disposition_records
    )
    all_files = set(tracked)
    return {
        "schema_version": 1,
        "repository": "dolphinesquidhunter-star/Squishums",
        "branch": branch,
        "commit": commit,
        "discovery_method": discovery_method,
        "inventory_method": (
            f"{discovery_method}; SHA-256 of exact bytes; line, JSONL-record, JSON-document, "
            "archive-member, or asset units by file type"
        ),
        "disposition_ledger": {
            "path": str(ledger_path.relative_to(root)),
            "exists": ledger_path.exists(),
            "record_count": len(disposition_records),
        },
        "semantic_disposition": disposition_metrics,
        "functional_integration": {
            "percent": disposition_metrics["functional_integration_percent"],
            "useful_units": disposition_metrics["useful_evidence_units_dispositioned"],
            "offline_verified_units": disposition_metrics["functionally_integrated_units"],
            "denominator_complete": disposition_metrics["functional_integration_denominator_complete"],
            "note": (
                "Offline functional integration is reported only after complete source accounting "
                "and resolution of all ambiguous/conflicting units."
            ),
        },
        "live_verification": {
            "percent": disposition_metrics["live_verification_percent"],
            "verified_units": disposition_metrics["live_verified_units"],
            "useful_units": disposition_metrics["useful_evidence_units_dispositioned"],
            "note": "Live verification is separate from offline integration and requires explicit live evidence references.",
        },
        "files": entries,
        "external_sources": external_sources,
        "unavailable_or_untracked_sources": [
            {
                "source_id": "local_dod_master_db",
                "status": "BUILT_LOCAL_ARTIFACT" if (root / "dod_master.db").exists() else "NOT_PRESENT",
                "note": "Local standalone runtime SQLite database (dod_master.db) excluded from tracked source inputs.",
            },
            {
                "source_id": "cartobot_src_3",
                "status": "RECONCILED_WITH_FALLBACK",
                "note": "Reconciled against unpacked Cartobot (3) reference and newer Dec 26 cartobot/ tree.",
            },
            {
                "source_id": "local_credentials",
                "status": "INTENTIONALLY_NOT_TRACKED",
                "note": "Credentials are excluded from source inventory and must never be added to the repository.",
            },
        ],
        "summary": {
            "file_count": len(entries),
            "tracked_file_unit_count": tracked_units,
            "external_discussion_unit_count": external_units,
            "unit_count": total_units,
            "parse_failures": sum(int(item["parse_failures"]) for item in entries),
            "tracked_database_files": sorted(
                p for p in all_files if p.lower().endswith((".db", ".sqlite", ".sqlite3"))
            ),
            "expected_but_not_tracked": [
                {"path": p, "tracked": p in all_files} for p in EXPECTED_BUT_NOT_TRACKED
            ],
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = build_inventory(args.root.resolve())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(report["summary"], sort_keys=True))
    print(
        "source_accounting="
        f"{report['semantic_disposition']['accounted_units']}/"
        f"{report['semantic_disposition']['total_units']} "
        f"({report['semantic_disposition']['source_accounting_percent']:.1f}%)"
    )
    if report["functional_integration"]["percent"] is None:
        print(
            "functional_integration=unmeasured (source accounting or useful-evidence denominator incomplete)"
        )
    else:
        print(f"functional_integration={report['functional_integration']['percent']}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
