# Evidence disposition ledger

This ledger is the semantic accounting layer used by `scripts/build_evidence_inventory.py`. The inventory generator records what exists; it does not decide whether the contents are useful or integrated.

## Unit model

Ranges are 1-based and inclusive within the source's `unit_count`:

- Text, Markdown, Python, shell, SVG, and DOT files: line units.
- JSONL: one unit per nonblank record.
- JSON: one document unit.
- ZIP: one unit per non-directory archive member.
- PNG/JPEG/WebP: one asset unit.
- GitHub issue/PR discussions: explicitly enumerated discussion/review-artifact units.

Every tracked-file disposition must include the exact `source_sha256` from the generated inventory. This prevents dispositions from silently carrying forward after a source changes. External discussion sources use `source_id` instead of `path`.

## Disposition record schema

Store one JSON object per line in `project_knowledge/EVIDENCE_DISPOSITIONS.jsonl`:

```json
{
  "path": "egg.txt",
  "source_sha256": "<exact SHA-256 from inventory>",
  "unit_kind": "line",
  "start_unit": 3374,
  "end_unit": 3375,
  "disposition": "useful",
  "reason": "Optional explanation for a useful claim.",
  "provenance": "egg.txt:3374-3375",
  "functional_status": "pending",
  "consumer": "",
  "runtime_path": "",
  "verification": [],
  "live_status": "not_attempted",
  "live_verification": []
}
```

Allowed `disposition` values:

- `useful`: a source unit contains a supported claim or observation worth retaining.
- `duplicate`: duplicate of a named canonical source; provide `reason`.
- `irrelevant_with_reason`: not relevant to the project; explain why.
- `conflicting`: conflicts with another source; cite both and leave unresolved until reconciled.
- `ambiguous`: cannot be interpreted safely; explain competing interpretations.
- `parse_failure`: could not be read or parsed; record the failure.

Ranges for a given source must not overlap. All units not covered by a valid disposition remain unprocessed. A missing source hash, stale hash, invalid range, missing reason, or overlapping range makes the inventory fail rather than silently inflating coverage.

## Functional integration

For a `useful` record, `functional_status` may be `pending`, `integrated`, `exercised`, or `offline_verified`. Only `offline_verified` contributes to the functional-integration numerator, and it requires:

- `provenance`: exact source location.
- `consumer`: runtime/help component that uses the claim.
- `runtime_path`: trace from ingestion through retrieval and the decision path.
- `verification`: at least one reproducible test/scenario reference.

The functional-integration percentage is withheld until every source unit is dispositioned and all conflicting/ambiguous units are resolved. This prevents a partial useful-evidence denominator from looking like complete progress.

## Live verification

Track `live_status` independently as `not_attempted`, `blocked`, or `live_verified`. A `live_verified` entry requires a `live_verification` reference. Offline replay never counts as live verification, and a live status does not replace the offline consumer/runtime/test references.

## Safety and provenance

- Never infer an outbound command from a state delta or an unpaired response.
- Keep missing command text as unknown/unpaired.
- Keep historical, help-documented, user-reported, inferred, conflicting, and unknown claims distinct.
- Do not include credentials or copy the local runtime database into the repository.
- Do not mark a claim integrated merely because it was added to a database; retrieval, decision-path use, and an offline brain/replay test are required.
