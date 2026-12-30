# Acceptance evidence standard

**Normative status: mandatory for every acceptance criterion in this repository workstream.** This standard applies to issue criteria, PR acceptance statements, audit findings, database/data-ingestion claims, map/screenshot deliverables, and runtime/gameplay claims. It is deliberately stricter than a CI-green check.

## 1. Allowed criterion statuses and gate

Each criterion must have exactly one stable, unique ID and one status:

- **PASS** — every required evidence field below is populated, the evidence is attached or durably linked, the commands/tests are reproducible, assertions actually execute, and an independent reviewer can reproduce the observed result.
- **FAIL** — a reproducible check contradicts the expected outcome or demonstrates the requirement is not met.
- **BLOCKED** — evidence is missing, inaccessible, ambiguous, contradictory, stale, non-reproducible, or insufficient for the exact claim.

Do not use COMPLETE, VERIFIED, CLOSED, DONE, or equivalent wording as a criterion status. These words may describe a work item only after its criterion is PASS and the evidence is linked. A test suite passing does not automatically make its parent acceptance criterion PASS.

**Gate rule:** all criteria in the workstream must be PASS for the workstream acceptance gate to pass. One FAIL or BLOCKED criterion blocks the gate. No criterion may be omitted, merged with another criterion, or silently removed. Changes to acceptance criteria require a dated, reviewed ledger update retaining the prior criterion and its disposition.

## 2. Required record for every criterion

Every criterion record must contain all of the following. A field that does not apply must say why; it must not be silently omitted. The criterion ledger uses explicit fields for verbatim requirement, status, expected outcome, evidence required, evidence artifact path/durable reference, exact sources, reproduction procedure, current observed result, actual unedited output/exit code, missing evidence, timestamp/version, and reviewer explanation.

1. **Criterion identity:** unique ID; verbatim acceptance requirement; status.
2. **Evidence reference:** exact repository path, immutable commit URL, GitHub Actions run/artifact ID, database repository/commit/path, or other durable reference. Link directly to the file/artifact that proves the claim, not only to a PR summary or workflow overview.
3. **Source/implementation identity:** exact source paths and relevant line/range, test file and test name, database table/record IDs, map/screenshot paths, or commit SHA involved.
4. **Reproduction procedure:** exact shell command, SQL, test invocation, tool version, prerequisites, fixture/input hashes, working directory, and environment assumptions needed by a reviewer. Commands must be executable as written or have clearly defined placeholders.
5. **Actual result:** attach unedited stdout and stderr (or an unedited database export / runtime trace), explicit exit code, assertion results, and generated artifact hashes. A test name, checkmark, status badge, screenshot of a dashboard, or prose summary is not test output.
6. **Expected versus observed:** state both values/results and identify each mismatch. Do not infer a pass from partial counts.
7. **Time and immutable version:** UTC timestamp, repository commit SHA, database SHA-256/schema version where relevant, and source input hashes.
8. **Reviewer explanation:** explain how the specific output supports the exact acceptance statement, including limitations and whether evidence is synthetic, mocked, offline replay, staging, or live.
9. **Evidence custody:** preserve the evidence packet without editing test output after capture; include a manifest with SHA-256 for each evidence file. A corrected report is a new artifact and must retain the superseded version.

Suggested per-criterion evidence directory:
`project_knowledge/evidence/<CRITERION-ID>/`
with `README.md`, `manifest.sha256`, exact commands, stdout/stderr, exit-code file, source/input manifest, result exports, and relevant traces. Do not put credentials, tokens, or private player data in the public repository; use access-controlled storage and link its immutable reference.

## 3. Evidence type requirements

### 3.1 Tests and code claims
- Assertions must execute against the code path and inputs named by the criterion.
- Preserve the full unedited command output and exit code; list Python/Node/runtime/dependency versions and commit.
- Negative tests must assert the prohibited action did not occur, not merely that an expected object was returned.
- Mocked, seeded, synthetic, stubbed, or simulated inputs must be labelled as such. They can prove only the explicitly scoped offline/simulation contract; they do not prove an observed live-game fact.
- A successful CI run proves only the tests and code revision actually executed by that run. A run on an older commit is historical evidence, not current-head evidence.

### 3.2 Database and ingestion claims
A database claim must include:
- exact source and destination database SHA-256, byte size, schema/version, SQLite version, and `PRAGMA integrity_check` output;
- executable SQL for relevant table/record counts and sampled rows, with the complete unedited results;
- source-to-destination manifest mapping each source file/hash/range/record to destination table and primary key(s), including duplicates, rejects, conflicts, transformations, and rejected-record reasons;
- provenance fields/foreign-key or equivalent trace for each retained record;
- pre/post row counts by domain and a deterministic content/checksum comparison;
- a repeat-run/idempotence test starting from the same baseline and proving the second run creates no unintended duplicates or changed records;
- rollback/backup evidence and proof the original input bytes remain unchanged.

`PRAGMA integrity_check = ok` establishes structural integrity only. It does not establish correctness, completeness, provenance, safe sharing, or runtime use. Populated tables and import-success messages alone do not satisfy an ingestion criterion.

### 3.3 Maps, screenshots, and other binary assets
For every asset individually record exact path, SHA-256, byte size, format, dimensions/resolution, successful retrieval result, source/provenance, and associated area/room/location key(s). Provide executable checks that retrieve/open each referenced asset and validate its bytes. Report missing, orphaned, duplicate, and ambiguous associations. Aggregate counts do not replace the per-asset manifest. A collage or a dashboard screenshot is not evidence that each expected asset exists and is associated with the correct location.

### 3.4 Runtime, planning, CommandGate, and game-response claims
For **offline runtime/replay criteria**, require one traceable scenario ID and a time-correlated trace containing:
1. hash-pinned source input and provenance;
2. exact SQL/query against the pinned operational/staging database and returned record IDs/values;
3. knowledge/context supplied to the real offline Botbrain/planner;
4. resulting planner decision and rationale;
5. the production CommandGate evaluation and allow/deny result;
6. exact outbound action captured or explicitly suppressed at the outbound boundary, with timestamp, plus proof that no live network/game command was sent;
7. expected-versus-observed offline result/state and assertions;
8. learning/write-back, if claimed, with destination records and provenance.

**A live game response is not required for an offline replay criterion.** Offline replay must use the real Botbrain decision path and production CommandGate, but may route outbound actions to a deny-by-default recording/suppression sink. Synthetic fixtures and simulated worlds must be labelled and cannot be represented as replay of historical gameplay.

For **live-game behavior claims**, additionally require an independently observed server/game response and verified resulting character/world state, time-correlated with the outbound command and prior decision trace. Live evidence must be obtained in the intended runtime under required authorization and safeguards; if no live session was performed, report LIVE as BLOCKED/NOT VERIFIED. A mock CommandGate, fake transport, manually seeded record, or synthetic server response cannot substantiate live behavior.

### 3.5 Negative claims and absence searches
For every claim that a file, source, record, artifact, command, or integration does not exist, record exact search scope: repository, branch/commit, directories, filename/pattern/SQL query, case-sensitivity, API pages/date range, excluded/private locations, and tool/error output. Include the complete search result and exit code. A negative search in one branch or one Drive folder cannot prove global absence.

## 4. Reproduction capture pattern

Run from a clean checkout at the recorded commit. Capture stdout and stderr separately, retain the command and exit code, and hash the evidence files. Example shell pattern (replace only the command and output names with the criterion's exact values):

```bash
set +e
<EXACT_COMMAND> >stdout.log 2>stderr.log
rc=$?
printf '%s\n' "$rc" >exit-code.txt
cat stdout.log
cat stderr.log >&2
printf 'EXIT_CODE=%s\n' "$rc"
exit "$rc"
```

The evidence manifest must hash the command file, stdout, stderr, exit-code file, input/source manifests, and generated result artifacts. Do not paste reconstructed or edited console output and call it raw output.

## 5. Criterion review checklist

Before assigning PASS, a reviewer must be able to answer yes to each:
- Is the criterion represented by exactly one stable ID?
- Is the evidence attached, immutable, accessible, and tied to the exact code/data commit?
- Do the reproduction commands run and contain real assertions?
- Are the full output and exit codes present and consistent with the claimed result?
- Do expected and observed results match for the whole requirement, not just a subset?
- Are DB provenance/SQL/idempotence, per-asset checks, or runtime/CommandGate/game-response traces present wherever applicable?
- Are synthetic/offline/live evidence classes explicitly distinguished?
- Can a reviewer reproduce the result without relying on the author's narrative?

Any "no" means BLOCKED (or FAIL where reproducible contrary evidence exists).

## 6. Current application

The criterion-by-criterion Issue #2 ledger is maintained in `project_knowledge/ISSUE_2_CRITERION_EVIDENCE_LEDGER.md`. At initial application all six Issue #2 criteria are individually BLOCKED: available code, historical CI summaries, the valid source database transfer, and offline fixtures do not yet collectively supply all required criterion-specific evidence. This is an evidence classification, not a claim that no useful work has been completed.
