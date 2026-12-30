# Independent engineering workstream — 2026-12-29

Owner: ChatGPT independent GitHub workstream. This is not Claude's exhaustive code audit and does not replace Hydrogen's implementation work.

## Verified repository baseline

| Ref / PR | State at inspection | Head SHA |
|---|---|---|
| main | Default branch; not modified by this workstream | 8ba04ff3913b31ddac3955eafef6d7dfd60c755e |
| PR #3 copilot/directional-log-replay → main | Open, non-draft; GitHub mergeable=false; 6 files | 248bc7127f8f69c081c25e70fff1920a5a227bbe |
| PR #7 issue-2/phase1-replay-accounting → main | Open draft, mergeable; 14 files; 3 commits behind main | 499a8541a737eabca4a0f4ecaf866b67de74bd4b |
| PR #8 issue-2/persistent-local-knowledge → PR #7 branch | Open draft, mergeable; 19 files; 72 commits ahead of base | 7b0049f4cc25376be9edf39ec8733a34e38b02b9 at initial inspection; later changes by this workstream only add/remove its DB-publisher workflow |
| PR #5 | Closed, merged; cleaned map/site capture | 08df4579380df78d1927221245f2cb192e9895ba |
| PR #6 | Closed, merged; restored historical telemetry/death-room annotations | 93c1fae94b405bc1115a656bde8e291fb1010bb9 |

Issue #2 remains open. Acceptance requires complete source-unit disposition and functional integration with provenance and exercised runtime paths; safe offline replay must suppress outbound commands; live evidence must be reported separately. No basis was found to mark it complete.

Other branches observed: Audit, cartobot/restore-site-telemetry-2026-12-28, cartobot/site-capture-2026-12-28, copilot/directional-log-replay, dolphinesquidhunter-star-Knowledge, knowledge-pack, issue-2/phase1-replay-accounting, issue-2/persistent-local-knowledge. Claude's Audit branch was not modified.

## CI and evidence

- PR #8 head 7b0049f4: evidence/replay workflow run 52624621236 completed success. DB-publisher run 52624612085 also completed success.
- Earlier DB-publisher run 52624521156 failed because release creation returned HTTP 403 (GITHUB_TOKEN lacked release permission); later workflow used Actions artifacts.
- PR #7's description reports a historical successful run on older code commit 53cca586...; this is not current-head verification.
- PR #3's description reports 12 replay tests and 10 post-implementation regression tests passed, but PR #3 currently reports mergeable=false and PR #7 separately ports those changes.
- Main contains Squishums_Hydrogen_Numbered_Audit_Report.md, pinned to old commit 31060ca... and explicitly saying no new tests were run for that report. It is not a fresh audit of current main.
- Main contains dod_bot_pkg/db.py and dod_bot_pkg/verify_launcher.py, including a read-only staging DB preflight/backup verifier. .gitignore excludes *.db, WAL/SHM, local credentials and backups.

## Database transfer and handling

The user-provided Drive file was successfully downloaded by GitHub Actions. The retrieved artifact named dod-master-database contained dod_master.db at 138,002,432 bytes. Extracted SHA-256:

07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712

Independent checks:
- PRAGMA integrity_check returned ok.
- 143 sqlite_master table entries (142 ordinary tables plus sqlite_sequence); zero views. Cartobot snapshots are dated 2026-12-17 and 2026-12-22, with the latest snapshot recording 43 areas, 2,511 rooms, 6,348 exits, 1,110 mobs and 638 items. The source DB has 0 cartobot_passages, 0 shops and 0 shop_items; it has 25 mob_drops rows. cartobot_items has price_text/price_copper and how_obtained fields, so item source/price leads exist, but shop inventory/pricing records are not populated.
- This is the original source DB, not an enriched/rebuilt DB and not a source-tree Git object.
- Keyword scan found password-related help text and redacted placeholders in raw logs; these are not evidence of an actual password. An earlier scan recorded no credential-assignment-pattern hits. Neither scan proves the personal operational DB is safe for public distribution. Treat it as sensitive pending review/minimization.
- No DB file is tracked on main.

The DB publisher workflow was added by this workstream to PR #8 and then removed. Three public Actions artifacts named dod-master-database were identified: 18187543162, 18189226097, 18187592569. Initial browser cleanup deleted zero. A narrowly scoped cleanup workflow using actions: write was added to PR #8 at commit 796669cce1cabbcbf39bbc877fcd3c1593eecac4. Run 52627799655 completed success; a fresh artifact listing showed zero remaining dod-master-database artifacts (206 total artifacts, with issue-2 evidence artifacts still present). The one-time cleanup workflow was then removed at commit 75ba973d7a07372813c2a518bb747915b0c2cef3. No raw DB was committed to Git.

## Cartobot source and capture

- PR #5 and PR #6 are merged. The Dec 28 site capture retains 46 areas, 2,587 rooms, 1,243 mobs, 737 items, 46 DOT maps, 46 SVGs and 124 PNG screenshots. PR #6 documents 1,687,213 visits, mob win/flee/death estimates, area danger counts and 1,336 map death-room markers.
- Main's recursive tree contains only cartobot-src (1).zip at root and under cartobot/. No cartobot-src (3) was found in main, the current Cartobot capture/restore branch trees, or the Audit branch tree inspected. A signed-in Drive search also found no cartobot-src (3). Drive search found cartobot_source_bundle(1).txt only in Trash (modified Dec 28) and Verification_Report_Latest.txt (modified Dec 9); neither is the requested source (3). The knowledge ledger records that source (3) was absent on disk and fallback was used. Source (3) is not confirmed integrated.
- No separate Dec 29 capture directory was found in inspected main tree; known committed site-capture folder is dated 2026-12-28. Do not relabel it Dec 29 without source evidence.

## Independent findings register

| ID | Severity | Source | Finding | Proposed fix | Status |
|---|---|---|---|---|---|
| CHATGPT-DB-01 | S1 exposure risk | ChatGPT + GitHub Actions | Original operational DB was published as public Actions artifacts. Artifact SHA matches Drive file; integrity is good, but public distribution is not a safe default for personal/session data. | Remove publisher; delete only named DB artifacts; verify no copies remain. Keep DB in controlled private storage pending sanitization. | Publisher and one-time cleanup workflow removed from PR #8. Run 52627799655 succeeded; post-cleanup artifact listing confirms zero dod-master-database artifacts. |
| CHATGPT-CART-01 | S2 | Repository tree + merged PRs + existing ledger | Current tree has only source (1) ZIPs; ledger notes source (3) absent and fallback used. Dec 28 world capture merged; no Dec 29 capture identified. | Hydrogen: identify authoritative source (3) bytes/hash/version and ingest only after provenance validation; reconcile against site capture. | Confirmed missing from inspected Git trees; elsewhere availability unverified. |
| CHATGPT-PR-01 | S2 | GitHub PR state | PR #3 is open/non-mergeable; PR #7 ports its directional replay changes but is 3 commits behind main; PR #8 depends on PR #7. | Reconcile PR #3/#7 duplicate implementation and refresh PR #7 base through its owner after conflict review. | Confirmed; no rebase/merge performed. |
| CHATGPT-DB-02 | S2 | SQLite artifact inspection | Source DB is valid but predates current Cartobot snapshot. Latest DB snapshot (2026-12-22): 43 areas/2,511 rooms/6,348 exits/1,110 mobs/638 items; zero cartobot_passages/shops/shop_items and 25 mob_drops. PR #8 readiness expects 46/2,587/1,243/737 plus 124/46/46 map assets. | Build offline from authoritative DB plus merged Dec 28 archive; validate counts, binary map assets, provenance and readiness. Explicitly preserve the absence of shop/transport source records as a coverage gap; do not synthesize shop stock/prices from item source text. | Confirmed mismatch and domain gaps; source DB untouched. |
| CHATGPT-CI-01 | S3 | GitHub Actions | Release route failed 403; artifact route passed. Cleanup run 52627799655 succeeded and fresh artifact listing shows zero DB artifacts. | Keep publisher absent; verify PR #8 evidence/replay CI on post-cleanup head. | Publisher removed; database artifacts deleted and absence verified. Latest evidence/replay CI on head 75ba973d7a07372813c2a518bb747915b0c2cef3 passed: runs 52627922145 and 52627909460 completed success. |
| CHATGPT-AUDIT-01 | Info | Existing audit report | Existing consolidated audit report is pinned to an old snapshot and says no new tests were run. | Keep Claude's ongoing current audit authoritative; this register covers independent operations/evidence only. | Confirmed; no duplicate full code audit attempted. |

## Independent work queue

| Rank | Task | Impact / urgency | Independence / effort / risk | Acceptance and verification |
|---|---|---|---|---|
| 1 | Remove public DB artifacts and stop publisher | Critical exposure containment | Independent; low effort; moderate risk (delete exact named artifacts only) | Publisher absent; only 3 named DB artifacts removed; issue-2 artifacts unchanged; re-list to confirm. |
| 2 | Reconcile DB against merged Dec 28 archive | High | Independent data engineering; medium effort/risk | Offline builder verifies input hashes; row counts match manifest; map binaries retained; original DB unchanged; integrity_check ok. |
| 3 | Reconcile PR #7 base drift and PR #3 overlap | High blocker | Independent metadata/diff; medium effort, low risk | Conflict-free integration plan; distinct remaining value; no branch rewrite by this workstream. |
| 4 | Add DB readiness/provenance regression tests | High | Independent; medium effort, low risk | Fresh/partial/stale DB and missing map/class/help fail closed; complete DB opens read-only and evidence query preserves provenance. |
| 5 | Verify Cartobot rooms/exits/mobs/items/shops/drops at runtime | High | Independent analysis; medium/high effort, medium risk | Trace DB records through queries/planner/gated command/outcome with provenance and representative tests. |
| 6 | Complete Issue #2 semantic disposition and integration metrics | High | Independent ledger work; high effort, low code risk | Every unit hash-bound and dispositioned; functional denominator explicit; exercised consumer paths only. |
| 7 | Refresh docs/CI claims | Medium | Independent; low effort/risk | No stale SHA or unsupported completion claims; offline/live distinction explicit. |

## Hydrogen handoff

1. Authoritative Cartobot source: project_knowledge/KNOWLEDGE_INTEGRATION_LEDGER.md row cartobot3_precedence_and_slist_preload; dod_bot_pkg/cartobot_importer.py and resolve_cartobot_bundle_path(). Confirm source (3) bytes/hash/version before ingestion. Current Git trees show only source (1) ZIPs. Add a regression preventing silent source (1) substitution when (3) is required, unless a documented fallback is deliberately selected.
2. DB readiness: dod_bot_pkg/brain.py, db.py, repository_knowledge.py, knowledge_access.py, PERSISTENT_KNOWLEDGE_ARCHITECTURE.md. PR #8 expects 46/2,587/1,243/737 and 124/46/46 map assets, while Drive DB predates these counts. Build offline only; startup remains read-only/importer-free.
3. Runtime consumers: planner.py, hunting.py, mapper.py, bosses.py. Verify room topology/exits, visits/danger, mob priors, item source/price text, shop price and drop data each reach an eligible runtime query/decision with historical provenance. The DB currently has 0 shop/shop_items, 0 Cartobot passages and 25 mob_drops; these gaps must remain explicit. Do not promote historical item leads to equip facts.
4. PR dependency: PR #7 is integration prerequisite for PR #8; PR #3 overlaps directional replay. Resolve ownership/duplication without overwriting concurrent work.

## Claude separation

Claude's Audit branch exists at observed head 3da594a2d1df6507a0d7505332dc2d99549cedf2. This workstream did not modify that branch or repeat a full source-code audit. Future overlap should be recorded as an independent confirmation and linked to Claude's finding rather than replacing its provenance.

## Completion rules

Offline tests are not live gameplay proof. DB integrity is not proof of safe public distribution or complete coverage. A row in SQLite is not proof of runtime use. No issue/PR is marked complete. No merge, rebase, force-push, main-branch change, live MUD connection, or production DB mutation was performed.


## Follow-up verification — 2026-12-30

### Private database repository verification

- Located and independently rechecked the private repository `Squishums-private-data`; its default branch is `main`.
- Latest database commit: `e42f1c7631a68d5b62ea99683a9ded018a27c316`.
- `dod_master.db` is stored through Git LFS at 138,002,432 bytes with SHA-256 `07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712`.
- Private repository workflow run [52630110130](https://github.com/dolphinesquidhunter-star/Squishums-private-data/actions/runs/52630110130) completed successfully. Logs confirm source download, exact byte-size/hash checks, SQLite `integrity_check = ok`, remote LFS re-fetch, and byte verification.
- Workflow-summary defect remains: its Path, Branch, Commit, File size, SHA-256 and SQLite integrity fields render empty although the actual job checks passed.
- This verifies the original DB's integrity and transfer, not that it has been enriched to meet PR #8's readiness thresholds. The DB coverage gaps recorded above remain.

### Updated pull-request baseline

| Ref / PR | Current state at follow-up | Head SHA |
|---|---|---|
| main | Unchanged default branch | `8ba04ff3913b31ddac3955eafef6d7dfd60c755e` |
| PR #7 | Open draft; 38 commits; 14 changed files; 3 commits behind main | `499a8541a737eabca4a0f4ecaf866b67de74bd4b` |
| PR #8 | Open draft; 75 commits; 18 changed files; based on PR #7 and 3 commits behind main | `75ba973d7a07372813c2a518bb747915b0c2cef3` |
| PR #9 | Open draft; documentation-only independent register | `36e7b1afcecf6e11d950249610c0c95ce6ec9dde` |
| PR #10 | New isolated Drive-import safety fix; open draft; 3 files | `dbeb1f05ebad95f1a65974fa048e6110f67068b6` |

PR #8's latest configured CI run [52627922145](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52627922145) passed. It exercises 66 targeted tests across nine suites and Python compilation; it is not a full repository test run.

### Additional code-review findings

| ID | Severity | Finding | Evidence / required follow-up |
|---|---|---|---|
| CHATGPT-KNOW-01 | S2 | PR #8 readiness counts do not prove complete class or archive coverage. | `brain.py::inspect_persistent_knowledge` counts 13 distinct class strings from `skills`, but does not verify the exact class set or each class's complete SLIST/level coverage. `archive_records` checks only a total minimum of 5,991; it does not validate per-dataset counts. `cartobot_exits` requires only one row. Add exact class and dataset-level coverage checks and negative fixtures. |
| CHATGPT-KNOW-02 | S2 | `knowledge_access.py` is not connected to the core runtime and its required FTS tables are absent from the canonical `SCHEMA_SQL`. | No imports/call sites were found in BotBrain, planner, hunting, bosses, mapper, world intelligence or the relevant tests. `KnowledgeRepository.available` therefore remains false for a standard database created from the branch schema unless an external process creates the missing tables. Either complete the schema/index/build/runtime path or remove/defer the unused layer. |
| CHATGPT-KNOW-03 | S3 | `KnowledgeRepository.run_template()` rejects normal SELECT statements. | Its guard uses `r"(?is)^SELECT\\\\b"` (literal backslash plus b rather than a word boundary); a direct Python check confirms `SELECT 1` does not match. Add tests for valid SELECT, prohibited writes, comments and multi-statement SQL before enabling this path. |
| CHATGPT-DB-03 | S2 | Drive-import preflight was stronger than its post-copy success handling. | In main's `server.ts`, the final verification result was parsed but its timeout, exit code and `ok` value were ignored; the endpoint could return `ok: true` after a failed final check. |
| CHATGPT-DB-04 | S2 | Database import can replace the workspace DB without an explicit BotBrain-stopped check. | The import route backs up and renames the database path but does not check whether the running BotBrain still has the previous SQLite file open. Require a stopped/closed brain or implement a controlled stop-import-restart protocol before using this route operationally. |
| CHATGPT-DB-05 | S3 | The Drive-import verifier's schema gate is intentionally narrow but its reported schema-match count is not enforced. | `db_import_verify.py` rejects missing eight core tables; it reports matching versus expected schema-table counts but does not fail on a low match count. Keep this distinct from PR #8's later data-coverage gate and test old-schema imports explicitly. |
| CHATGPT-START-01 | S3 | Workbench Start Brain does not request the existing-DB requirement. | The UI posts an empty body to `/api/ops/brain/start`; the server only adds `--require-existing-db` when `requireExistingDb === true`. A missing DB can therefore be created as a blank SQLite file and then gated as empty. It does not authorize gameplay, but it contradicts the strict existing-database startup contract. |
| CHATGPT-TEST-01 | S2 | The named offline level 1–100/remort test is a checkpoint-planning fixture, not a progression simulation. | `test_09_offline_progression_lv1_to_100_and_dualclass_remort` manually writes levels 1, 10, 25, 50, 75, 80, 90 and 100 into character state, seeds seven Warrior skills, and uses a fake transport. It tests planning/remort decisions but not XP gain, combat-driven level-ups, quests, or continuous autonomous progression. |

### Independent implementation completed

Created isolated draft [PR #10](https://github.com/dolphinesquidhunter-star/Squishums/pull/10) from current main. It:
- Fails the Drive import request if final on-disk verification times out, exits nonzero, cannot be parsed, or reports `ok: false`.
- Restores the previous database and available WAL/SHM sidecars on failure, or removes the newly copied DB when no prior DB existed.
- Adds a route regression that passes staged verification, injects a failure in final verification, and checks that the original database bytes are restored.
- Adds focused CI for the route tests and TypeScript type-check.

PR #10 Actions run [52650419017](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52650419017) completed successfully: dependency installation, Drive database import route tests, and TypeScript type-check all passed. PR #10 remains draft and unmerged; main was not modified.

### Updated priority and ownership

1. **Hydrogen — highest priority:** build a staging copy from the verified original DB plus the accepted Dec 28 archive; preserve the original DB/hash; validate all row and asset counts; do not claim readiness until the real staged DB passes the exact PR #8 checks. Keep missing shop/shop-item/passage data explicit and do not synthesize it.
2. **Hydrogen — readiness correctness:** validate exact class identities and per-class SLIST/level coverage; validate each archive dataset separately, not only aggregate totals; add failure tests for missing classes, incomplete skills, and missing map/data subsets.
3. **Hydrogen — decision-path completion:** trace shopkeepers, shop inventories/prices, drops, passages, item acquisition and map topology through real database queries to planner decisions and CommandGate outcomes. Current DB has no shop/shop-item/passage rows and only 25 mob-drop rows.
4. **ChatGPT — independent main-branch maintenance:** PR #10 contains the first completed isolated fix. Next candidates are the Start Brain existing-DB contract and a safe import-while-brain-running guard, each with tests and separate review.
5. **ChatGPT + Claude — reconciliation:** compare future Claude audit findings with this register and Hydrogen's commits without duplicating the exhaustive audit.
6. **Issue #2 completion:** source dispositions remain 0/71,588 in the latest PR #7 inventory; functional integration and live verification remain incomplete. The synthetic progression fixture is not live or continuous progression proof.

No PR was merged, no default-branch code was changed, and no production/Drive database was modified.


## Mandatory criterion-level evidence gate — 2026-12-29

The user-defined evidence standard is now codified in `project_knowledge/ACCEPTANCE_EVIDENCE_STANDARD.md`. The Issue #2 acceptance criteria are individually identified in `project_knowledge/ISSUE_2_CRITERION_EVIDENCE_LEDGER.md`. All six are BLOCKED at this assessment; none is marked PASS/COMPLETE/VERIFIED/CLOSED. The overall Issue #2 acceptance gate is BLOCKED.

Every criterion now requires its own immutable evidence packet: exact source/commit/database hashes; source/record/asset identity; executable commands or SQL; unedited stdout/stderr and exit codes; expected-versus-observed results; timestamp; and a reviewer-verifiable explanation. Database ingestion additionally requires source-to-record mapping, rejects, per-domain SQL counts, provenance, deterministic comparisons, repeat-run/idempotence and rollback checks. Map assets require per-file hashes, retrieval, metadata and location association. Offline runtime/replay claims require DB query/return → planner decision → production CommandGate evaluation → outbound action capture/suppression and an asserted offline result. Live-game claims additionally require an independently observed server response. AC-003 is an offline replay criterion and does not require a live game response. Simulated/mock/offline results remain explicitly separate from live-game proof.

**No overall acceptance gate can pass while any criterion remains FAIL or BLOCKED.** Historical workflow summaries and test/code presence have been treated as candidate references only, not as acceptance proof.


## Corrected three-workstream criterion ledger — assessment 2026-12-30

**Assessment timestamp (UTC, canonical):** 2026-12-30T02:12:29Z.
**Supplementary local time:** 2026-12-29T21:12:29-05:00 [America/Detroit].
**Timestamp source:** the time service returned 2026-12-29T20:12:29-06:00; converted to canonical UTC, then rendered in America/Detroit (UTC−05:00). UTC is canonical.

The criterion ledger has been expanded without replacing or renumbering the six original Issue #2 acceptance requirements. It now contains 21 separate criteria:
- Original Issue #2: ISSUE2-AC-001 through ISSUE2-AC-006 (6).
- AUDIT: AUDIT-AC-001 through AUDIT-AC-005 (5).
- INGESTION: INGESTION-AC-001 through INGESTION-AC-004 (4).
- RUNTIME INTEGRATION: RUNTIME-AC-001 through RUNTIME-AC-006 (6).

**All 21 are BLOCKED. None is PASS. The overall acceptance gate remains BLOCKED.** The extra criteria are additional acceptance obligations, not evidence of completion.

### AC-003 correction

AC-003 requires a hash-pinned historical input to traverse the real offline Botbrain decision path, with database retrieval, planner decision/rationale, production CommandGate evaluation, safe outbound capture/suppression, expected-versus-observed offline result, regression evidence and repeatability. **A live game response is not required for AC-003.** Live server responses and live character state are separately gated evidence and cannot be inferred from offline replay.

### Evidence-record schema

Every original and new criterion now specifies verbatim requirement, status, expected outcome, evidence required, evidence-artifact path/durable reference, exact source paths/records/assets, reproduction procedure, current observed result, actual unedited output/exit-code availability, missing evidence, timestamp/version and reviewer explanation. Not-yet-created evidence packet paths are explicitly marked missing. Historical summaries, code/test presence, mock/synthetic fixtures, populated-table counts and database transfer/integrity checks remain candidate context only and do not satisfy functional criteria.

### Reproducible documentation validator

New validator: `scripts/validate_issue2_criterion_ledger.py`. CI workflow: `.github/workflows/criterion-ledger-validation.yml`. The validator checks all 21 expected unique IDs, every required criterion field, BLOCKED statuses, preservation of the six original acceptance sentences, the AC-003 offline/live boundary, canonical UTC timestamp, and local relative-link resolution. It expressly reports that documentation validation does not functionally verify database ingestion, runtime, progression or live gameplay.

The new criteria remain BLOCKED until each exact criterion-specific packet is independently reproduced and reviewed. This update documents requirements and gaps; it does not claim the criteria have been met.


## Independent final verification record — 2026-12-30

**Assessment timestamp (UTC, canonical):** 2026-12-30T02:12:29Z.
**Supplementary local time:** 2026-12-29T21:12:29-05:00 [America/Detroit].
**Timestamp evidence:** time service returned `2026-12-29T20:12:29-06:00`; conversion gives `2026-12-30T02:12:29Z`, and the declared America/Detroit winter offset gives `2026-12-29T21:12:29-05:00`.

### Immutable criterion-document references

The following documents are pinned to immutable commit `96ca052334ed7f3a19130f437379fd0430f8539b` (their content is unchanged by subsequent register-only updates):
- [Acceptance Evidence Standard](https://github.com/dolphinesquidhunter-star/Squishums/blob/96ca052334ed7f3a19130f437379fd0430f8539b/project_knowledge/ACCEPTANCE_EVIDENCE_STANDARD.md)
- [Issue #2 Criterion-to-Evidence Ledger](https://github.com/dolphinesquidhunter-star/Squishums/blob/96ca052334ed7f3a19130f437379fd0430f8539b/project_knowledge/ISSUE_2_CRITERION_EVIDENCE_LEDGER.md)
- [Criterion ledger validator](https://github.com/dolphinesquidhunter-star/Squishums/blob/96ca052334ed7f3a19130f437379fd0430f8539b/scripts/validate_issue2_criterion_ledger.py)
- [Criterion-ledger validation workflow](https://github.com/dolphinesquidhunter-star/Squishums/blob/96ca052334ed7f3a19130f437379fd0430f8539b/.github/workflows/criterion-ledger-validation.yml)

### Corrected AC-003 boundary

AC-003 is an offline replay criterion. It requires hash-pinned historical input to traverse the real offline Botbrain decision path; database retrieval, planner context/decision/rationale, production CommandGate evaluation, outbound capture/suppression and zero network/game writes; expected-versus-observed offline result; trace-backed regression; and repeatability. **A live game response is not required for AC-003.** Live server response and character-state verification remain separate evidence for any live gameplay claim.

### Criterion accounting

- Original Issue #2 criteria, unchanged: `ISSUE2-AC-001` through `ISSUE2-AC-006` (6).
- AUDIT: `AUDIT-AC-001` through `AUDIT-AC-005` (5).
- INGESTION: `INGESTION-AC-001` through `INGESTION-AC-004` (4).
- RUNTIME INTEGRATION: `RUNTIME-AC-001` through `RUNTIME-AC-006` (6).

All 21 criteria have their own status, expected outcome, evidence requirement, packet path/reference, exact sources, reproduction procedure, observed result, raw-output/exit-code statement, missing evidence, timestamp/version and reviewer explanation. **All 21 remain BLOCKED.** Documentation of these criteria is not completion evidence.

### Reproducible validation and raw result

Validated PR merge ref for branch head `f4c697ead273fcf17252738d7d3e1a61e2f6d76c` using [Actions run 52660470082](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52660470082), job `162967271008`, runner Ubuntu 26.04, CPython 3.12.16, Git 2.56.1. The successful job checked out merge ref `021a9982ca27d80b62c755f3f3a8d6d84eb91b00`, which merged this PR head into the then-current main base for the PR validation only; it did not change the main branch.

Commands executed by the workflow:
```bash
python scripts/validate_issue2_criterion_ledger.py --root "$GITHUB_WORKSPACE"
python -m py_compile scripts/validate_issue2_criterion_ledger.py
git diff --check origin/main...HEAD
```

Unedited validator stdout:
```text
PASS: 21 unique criterion IDs present (6 original + 5 AUDIT + 4 INGESTION + 6 RUNTIME)
PASS: all 21 criteria explicitly BLOCKED and include all 12 required record fields
PASS: six original Issue #2 requirement sentences preserved exactly
PASS: AC-003 requires offline Botbrain + CommandGate trace and explicitly does not require a live response
PASS: offline/live distinction, canonical UTC timestamp and America/Detroit supplementary timestamp present
PASS: standard/register relative links resolve; overall gate remains BLOCKED
SCOPE: documentation validation only; no DB, ingestion, runtime, progression, or live-game criterion is functionally verified
```

Exit/result: validator step success; Python compile step success; whitespace check success; workflow run conclusion `success`. The exact job log is durable under run 52660470082. Earlier failed validator runs are retained in Actions history: run 52660291566 exposed a timestamp-label regex bug; run 52660371935 exposed trailing Markdown whitespace. Both issues were corrected, and the later successful run passed all three steps. The failed attempts are not deleted or hidden.

### Diff and scope

Relative to the user-designated starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`, this workstream changed three existing documents and added two documentation-validation files:
- Modified `project_knowledge/ACCEPTANCE_EVIDENCE_STANDARD.md`.
- Modified `project_knowledge/ISSUE_2_CRITERION_EVIDENCE_LEDGER.md`.
- Modified `project_knowledge/INDEPENDENT_WORKSTREAM_REGISTER.md`.
- Added `scripts/validate_issue2_criterion_ledger.py`.
- Added `.github/workflows/criterion-ledger-validation.yml`.

No production Botbrain code, main branch, database, source captures, maps, screenshots or game assets were modified. No database import/update, live game action, merge or rebase was performed.

### Link verification limitation

The validator confirmed all relative Markdown links resolve. The GitHub connector fetched the seven public Issue/PR/Actions references used by the documents. The two links into `Squishums-private-data` returned GitHub API 404 to this connector, consistent with their private-repository access boundary; they are retained as owner-private references and are **not claimed independently link-verified in this pass**.

### Gate

**OVERALL ACCEPTANCE GATE: BLOCKED.** The Actions success proves only the documentation validator, compilation and whitespace checks at the tested PR revision. It does not prove database/schema completeness, ingestion, asset associations, knowledge retrieval, planner causality, CommandGate runtime behavior, character isolation, equipment reconciliation, progression or live gameplay. All criterion-specific evidence packets remain outstanding; no criterion has been promoted to PASS.


### Subsequent validator hardening and retained failed runs

The ledger schema was further tightened so every criterion, including the 15 additive AUDIT/INGESTION/RUNTIME records, has an explicit **Verbatim requirement** field. The validator now requires that field on all 21 records and reports the correct total of 12 required fields (verbatim requirement plus the 11 evidence/status fields).

The workflow history intentionally retains the following failed attempts:
- Run [52660753467](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52660753467): criterion validator passed and Python compilation passed; `git diff --check` failed solely on two trailing-whitespace lines in this register's appended timestamp block (exit code 2). Both lines were cleaned.
- Earlier run [52660751032](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52660751032) is also retained in Actions history; its run result is not treated as final evidence.

The successful earlier full PR check remains [run 52660470082](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52660470082), which passed the validator, `py_compile`, and `git diff --check` before the later timestamp/requirement-field hardening. Fresh final PR validation: [run 52660891869](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52660891869) completed with conclusion `success` on branch head `cada575bef757489fb6e6f7d248f37ee40feef49` (PR merge ref `5ac2267ce026af9f9e9444f5a31d461b1ad189d5`). Its raw job log records the 21-ID / 12-field / original-wording / AC-003 / link checks as PASS, followed by successful `py_compile` and `git diff --check`. This is documentation validation only, not functional evidence for any acceptance criterion.



## Functional continuation after the documentation baseline — 2026-12-30

The Issue #2 work continued on a new isolated feature branch rather than changing PR #9:

- Base: `6a268363c9425732de23a8c7d5a7cab251cd544e`.
- Branch: `chatgpt/issue2-functional-work-2026-12-30`.
- Functional code commit / tested implementation revision: `1426284eec5d8769682df1e0eb5df7215592324b`.
- [Compare to PR #9 baseline at the implementation-test commit](https://github.com/dolphinesquidhunter-star/Squishums/compare/6a268363c9425732de23a8c7d5a7cab251cd544e...1426284eec5d8769682df1e0eb5df7215592324b): 18 commits ahead, 0 behind, 10 changed files.
- [Exact-head functional Actions run](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52674699064), job `163014080684`: success.

### Functional changes

Added `dod_bot_pkg/persistent_knowledge.py` with provenance-aware read-only sidecar retrieval. BotBrain can now accept `DOD_PERSISTENT_KNOWLEDGE_DB` or `--persistent-knowledge-db`; the path is checked against the operational DB and opened using SQLite read-only/query-only mode. The adapter retrieves archived areas, rooms, mobs, items, drops, shops/prices (zero records in current source DB), help, skills, spells/classes, quests, trainers and map assets. Historical routes are marked non-reconciled and never authorize movement.

The planner's in-room target ranker now uses current safety exclusions, operational avoid guidance, XP/minute and current consider verification before archived Cartobot mob caution as a deterministic secondary tie-break. A synthetic test exercises the production ranker into `CommandGate.send` with a capture sink; no live transport is used.

Added character-keyed inventory/equipment snapshot and event tables. Complete inventory and equipment command outputs are stored with raw response SHA-256, observation time and evidence-source labels. Deltas remain non-causal. Full equipment snapshots can replace stale slots; unheaded partial output cannot clear them. The inventory parser now records only when it sees an authoritative carrying/weight header. Tests cover changed/removed equipment, empty inventory, observed inventory removal, duplicate-safe snapshot storage and two-character isolation. This does not yet classify item changes as purchases, sales, loot, consumption, destruction, disarm, mob pickup or corpse recovery.

### Actual DB audit / ingestion state

The mounted original operational DB is `07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712` (138,002,432 bytes); it remains unchanged. Read-only audit: 142 user tables, 181 indexes, integrity `ok`, no FK violations. The before-import backup has the same SHA.

The isolated destination `dod_master_issue2_functional.db` has SHA-256 `9d063b45b4ca32783ef53cadc5ad1b9f8e359256a3526615d75b87d26c8b5f43` (162,684,928 bytes), integrity `ok`, 0 FK violations. The one-time importer populated 20,412 records in 10 datasets and 185 assets, zero rejected records, zero asset hash failures. Two subsequent runs added zero record/asset payloads and reported all records/assets unchanged. The first repeat completed 185 asset source-to-record mapping rows missing from the first-run export (20,412 mappings initially; 20,597 thereafter). The second repeat preserved 20,597 mappings. The run journal is append-only and the SQLite file SHA changes per run; logical payload idempotency is established after this mapping reconciliation, not byte-for-byte file idempotency. First run manifest-core SHA-256 `839fd951fff36cf9e6c61eb23ceec5594e38013dd0261cda1259927cdae27179`; reconciled repeat manifest-core SHA-256 `aeab107cf1d7a60754a24c15470776c78d3a964c4a6069311cf8ea6c7efd8b23`. The first `source-to-record.jsonl` has 20,412 lines; repeat exports have 20,597, including all 185 binary assets.

Critical ingestion gap remains: zero archived rooms/exits match the operational local room/exit keys, 178 of 6,524 archived exits are incomplete, and historic routes cannot be safely promoted to live routes. Screenshot/map assets are hashed and retained, but exact room association is incomplete. Shops and shop_items have zero source rows. The original source DB and Cartobot capture source were never opened for write.

### Exact-head validation

Run [52674699064](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52674699064) checked out exact commit `1426284eec5d8769682df1e0eb5df7215592324b` and passed:

- `test_persistent_knowledge.py`: 11 tests.
- `test_config.py`: 6 tests.
- `test_equipment.py`: 10 tests.
- `test_command_gate.py`: 3 tests.
- `test_brain.py`: 6 tests.
- Python compilation of changed runtime modules and tests.
- `git diff --check origin/main...HEAD` (passed on the exact implementation test SHA before the ledger/register-only follow-up; a fresh combined run will validate the final document edits).

All 36 tests are synthetic or isolated/offline tests. The pass is not live gameplay evidence and does not prove a complete historical-log replay through the full BrainBot loop. No live MUD connection or command was attempted.

### Scope clarification

Earlier sections accurately describe what the PR #9 documentation-only branch had done at that point. They are not a claim that the later independent feature branch is documentation-only. The feature branch contains the functional changes above. PR #9 itself remains the separate draft documentation workstream; no PR was opened for the feature branch, no merge was performed, and main was not modified.

### Remaining blockers

Private repository `Squishums-private-data` returned API 404 through the authenticated GitHub connection, and unmounted Google Drive materials are not covered by the 13-item mounted inventory. Do not treat inaccessible locations as empty. The complete source inventory/coverage, claim-level ingestion disposition, full hash-pinned runtime replay, full causal item lifecycle reconciliation, real restoration exercise, and earned progression/remort evidence remain outstanding. All 21 acceptance groups remain **BLOCKED**; none is PASS.
