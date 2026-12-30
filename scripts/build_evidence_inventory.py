#!/usr/bin/env python3
"""Build a reproducible inventory of tracked Squishums evidence sources.

This inventories artifacts and counts units; it deliberately does not claim that
an inventoried line/record has been semantically reviewed or integrated.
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
    "GPT3.txt", "GPTR.txt", "GPTR2.txt", "2026-12-20#23-05-18.txt",
    "LL.txt", "kzi.txt", "egg.txt", "areas.txt", "README.md",
    "cartobot-src (1).zip", "SQUISHUMS_GAMEPLAY_ACCEPTANCE_TESTS.md",
    "Squishums_Hydrogen_Numbered_Audit_Report.md",
}
SOURCE_DIRS = (
    "docs/", "project_knowledge/", "public/assets/aistudio/",
    "cartobot/", "knowledge/cartobot/site-capture/2026-12-28/",
)
TEXT_SUFFIXES = {".txt", ".md", ".py", ".dot", ".svg", ".sh", ".yml", ".yaml"}
STRUCTURED_SUFFIXES = {".json", ".jsonl"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
# Snapshot count verified with the GitHub issue-comments endpoint on 2026-12-30.
# Keep this explicit and refresh it whenever the external-source inventory is rerun.
ISSUE_2_COMMENT_COUNT_SNAPSHOT = 18

EXPECTED_BUT_NOT_TRACKED = (
    "cartobot-src (3).zip",
    "dod_local_credentials.json",
    "dod_master.db",
)


def is_evidence_path(path: str) -> bool:
    if path in {"project_knowledge/EVIDENCE_DISPOSITIONS.md", "project_knowledge/EVIDENCE_DISPOSITIONS.jsonl"}:
        return False
    return path in ROOT_FILES or path.startswith(SOURCE_DIRS)


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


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
                    {"name": item.filename, "size_bytes": item.file_size, "crc32": f"{item.CRC:08x}"}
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




def _repository_file_metadata(rel: str, raw: bytes) -> dict[str, Any]:
    """Account for every tracked repository file, including code and binary assets."""
    try:
        decoded = raw.decode("utf-8-sig")
        encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
        line_count = len(decoded.splitlines())
        file_kind = "text"
    except UnicodeDecodeError:
        encoding = "binary"
        line_count = None
        file_kind = "binary"
    return {
        "path": rel,
        "suffix": Path(rel).suffix.lower(),
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "encoding": encoding,
        "line_count": line_count,
        "file_kind": file_kind,
        "evidence_scope": is_evidence_path(rel),
    }



VALID_DISPOSITIONS = {
    "useful", "duplicate", "irrelevant_with_reason",
    "conflicting", "ambiguous", "parse_failure",
}


def _calculate_disposition_metrics(
    entries: list[dict[str, Any]],
    external_sources: list[dict[str, Any]],
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    sources: dict[str, dict[str, Any]] = {
        str(item["path"]): item for item in entries
    }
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
        if start < 1 or end < start or end > unit_count:
            raise ValueError(f"Disposition {index} has invalid range {start}-{end} for {source_id}")
        disposition = str(record.get("disposition") or "")
        if disposition not in VALID_DISPOSITIONS:
            raise ValueError(f"Disposition {index} has invalid status {disposition!r}")
        if disposition != "useful" and not str(record.get("reason") or "").strip():
            raise ValueError(f"Disposition {index} needs a reason for {disposition}")
        if "path" in source and record.get("source_sha256") != source.get("sha256"):
            raise ValueError(f"Disposition {index} has stale or missing source_sha256 for {source_id}")
        if record.get("unit_kind") != source.get("unit_kind"):
            raise ValueError(f"Disposition {index} has wrong unit_kind for {source_id}")

        spans = intervals.setdefault(source_id, [])
        for prior_start, prior_end in spans:
            if start <= prior_end and end >= prior_start:
                raise ValueError(f"Disposition {index} overlaps {source_id} units {prior_start}-{prior_end}")
        spans.append((start, end))
        span_count = end - start + 1
        accounted += span_count
        if disposition == "useful":
            useful += span_count
            functional_status = str(record.get("functional_status") or "pending")
            if functional_status not in {"pending", "integrated", "exercised", "offline_verified"}:
                raise ValueError(f"Disposition {index} has invalid functional_status {functional_status!r}")
            if functional_status == "offline_verified":
                required_fields = ("consumer", "runtime_path", "provenance")
                missing = [name for name in required_fields if not str(record.get(name) or "").strip()]
                if missing:
                    raise ValueError(
                        f"Disposition {index} needs {', '.join(missing)} for verified integration"
                    )
                if not record.get("verification"):
                    raise ValueError(f"Disposition {index} needs verification references for verified integration")
                integrated += span_count
            live_status = str(record.get("live_status") or "not_attempted")
            if live_status not in {"not_attempted", "blocked", "live_verified"}:
                raise ValueError(f"Disposition {index} has invalid live_status {live_status!r}")
            if live_status == "live_verified":
                if not record.get("live_verification"):
                    raise ValueError(f"Disposition {index} needs live_verification references")
                live_verified += span_count
        elif disposition in {"conflicting", "ambiguous"}:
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
        "note": "Only non-overlapping ranges with a valid disposition count. Functional integration is withheld until every source unit is dispositioned and all conflicts/ambiguities are resolved.",
    }


def _read_disposition_ledger(root: Path) -> tuple[Path, list[dict[str, Any]]]:
    ledger_path = root / "project_knowledge" / "EVIDENCE_DISPOSITIONS.jsonl"
    if not ledger_path.exists():
        return ledger_path, []
    records: list[dict[str, Any]] = []
    for line_number, line in enumerate(ledger_path.read_text(encoding="utf-8").splitlines(), start=1):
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
    tracked = _git("ls-files", "-z").split("\0")
    tracked_paths = sorted(p for p in tracked if p)
    repository_files = [
        _repository_file_metadata(rel, (root / rel).read_bytes())
        for rel in tracked_paths
    ]
    untracked_paths = [p for p in _git("ls-files", "--others", "--exclude-standard", "-z").split("\0") if p]
    ignored_paths = [p for p in _git("ls-files", "--others", "--ignored", "--exclude-standard", "-z").split("\0") if p]
    paths = sorted(p for p in tracked_paths if is_evidence_path(p))
    entries: list[dict[str, Any]] = []
    for rel in paths:
        path = root / rel
        raw = path.read_bytes()
        category = (
            "gameplay_or_help_capture" if rel in {
                "GPT3.txt", "GPTR.txt", "GPTR2.txt",
                "2026-12-20#23-05-18.txt", "LL.txt", "kzi.txt", "egg.txt",
            } else "cartobot_reference" if rel.startswith("cartobot/") or rel == "cartobot-src (1).zip"
            else "world_map_snapshot" if rel.startswith("knowledge/cartobot/site-capture/")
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
            "unit_count": 1 + ISSUE_2_COMMENT_COUNT_SNAPSHOT,
            "disposition": "UNPROCESSED",
            "note": f"Issue body plus {ISSUE_2_COMMENT_COUNT_SNAPSHOT} comments verified through the GitHub issue-comments endpoint on 2026-12-30.",
        },
        *[
            {
                "source_id": f"github_pr_{number}",
                "url": f"https://github.com/dolphinesquidhunter-star/Squishums/pull/{number}",
                "unit_kind": "review_artifact",
                "unit_count": 3 if number == 8 else 2,
                "disposition": "UNPROCESSED",
                "note": "PR description and patch; PR #8 additionally includes one review artifact. Commit metadata is provenance, not a separate evidence unit.",
            }
            for number in (3, 7, 8, 9, 10, 11, 14)
        ],
        {
            "source_id": "cartobot_src_3_user_library",
            "unit_kind": "archive_member",
            "unit_count": 6,
            "sha256": "23fa681d32e48fb683243a11c573c7abf35ce71676510c53c0703381f0c93fee",
            "disposition": "UNPROCESSED",
            "note": "Authoritative user Library file cartobot-src (3).zip; SHA-256 verified from the exact 228,548-byte archive. Six non-directory source members are present. It is not tracked in the Git repository and must not be replaced by the older embedded Cartobot fallback.",
        },
    ]
    external_units = sum(int(item["unit_count"]) for item in external_sources)
    total_units = tracked_units + external_units
    ledger_path, disposition_records = _read_disposition_ledger(root)
    disposition_metrics = _calculate_disposition_metrics(entries, external_sources, disposition_records)
    git_files = set(tracked)
    return {
        "schema_version": 1,
        "repository": "dolphinesquidhunter-star/Squishums",
        "branch": _git("branch", "--show-current"),
        "commit": _git("rev-parse", "HEAD"),
        "inventory_method": "git ls-files; SHA-256 of exact tracked bytes; line, JSONL-record, JSON-document, archive-member, or asset units by file type",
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
            "note": "Offline functional integration is reported only after complete source accounting and resolution of all ambiguous/conflicting units.",
        },
        "live_verification": {
            "percent": disposition_metrics["live_verification_percent"],
            "verified_units": disposition_metrics["live_verified_units"],
            "useful_units": disposition_metrics["useful_evidence_units_dispositioned"],
            "note": "Live verification is separate from offline integration and requires explicit live evidence references.",
        },
        "files": entries,
        "repository_files": repository_files,
        "untracked_files": sorted(untracked_paths),
        "ignored_files": sorted(ignored_paths),
        "external_sources": external_sources,
        "unavailable_or_untracked_sources": [
            {
                "source_id": "local_dod_master_db",
                "status": "NOT_TRACKED_OR_AVAILABLE_IN_REPOSITORY",
                "note": "The project notes refer to a local runtime SQLite database; no database file is tracked in this repository snapshot.",
            },
            {
                "source_id": "cartobot_src_3",
                "status": "AVAILABLE_IN_USER_LIBRARY_NOT_TRACKED",
                "note": "Exact user Library file cartobot-src (3).zip is available and verified (228,548 bytes; SHA-256 23fa681d32e48fb683243a11c573c7abf35ce71676510c53c0703381f0c93fee). It is not present in the repository checkout; keep it authoritative for source comparison and do not substitute the older embedded fallback.",
            },
            {
                "source_id": "local_credentials",
                "status": "INTENTIONALLY_NOT_TRACKED",
                "note": "Credentials are excluded from source inventory and must never be added to the repository.",
            },
            {
                "source_id": "prior_chat_corrections",
                "status": "PARTIALLY_CAPTURED_IN_TRACKED_GAME_MECHANICS",
                "note": "Known user-reported corrections are summarized in project_knowledge/GAME_MECHANICS.md with USER-REPORTED labels. The complete historical chat archive is not available as a line-addressable source, so completeness of prior-chat capture remains unverified.",
            },
        ],
        "summary": {
            "file_count": len(entries),
            "repository_file_count": len(repository_files),
            "repository_total_bytes": sum(int(item["size_bytes"]) for item in repository_files),
            "repository_text_line_count": sum(int(item["line_count"] or 0) for item in repository_files),
            "untracked_file_count": len(untracked_paths),
            "ignored_file_count": len(ignored_paths),
            "tracked_file_unit_count": tracked_units,
            "external_discussion_unit_count": external_units,
            "unit_count": total_units,
            "parse_failures": sum(int(item["parse_failures"]) for item in entries),
            "tracked_database_files": sorted(
                p for p in git_files if p.lower().endswith((".db", ".sqlite", ".sqlite3"))
            ),
            "expected_but_not_tracked": [
                {"path": p, "tracked": p in git_files, "exists_in_checkout": (root / p).exists(), "ignored": p in ignored_paths, "available_in_user_library": p == "cartobot-src (3).zip"} for p in EXPECTED_BUT_NOT_TRACKED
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
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], sort_keys=True))
    print(
        "source_accounting="
        f"{report['semantic_disposition']['accounted_units']}/"
        f"{report['semantic_disposition']['total_units']} "
        f"({report['semantic_disposition']['source_accounting_percent']:.1f}%)"
    )
    if report["functional_integration"]["percent"] is None:
        print("functional_integration=unmeasured (source accounting or useful-evidence denominator incomplete)")
    else:
        print(f"functional_integration={report['functional_integration']['percent']}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
