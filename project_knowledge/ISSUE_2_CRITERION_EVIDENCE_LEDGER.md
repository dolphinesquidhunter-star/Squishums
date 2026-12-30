# Issue #2 criterion-to-evidence ledger

Issue: [#2 — Integrate gameplay evidence into Botbrain with measurable coverage and replay verification](https://github.com/dolphinesquidhunter-star/Squishums/issues/2)

**Assessment timestamp:** 2026-12-29T19:47:00-06:00 (America/Detroit; GitHub repository state inspected immediately before this ledger update).  
**Applicable standard:** [ACCEPTANCE_EVIDENCE_STANDARD.md](./ACCEPTANCE_EVIDENCE_STANDARD.md).  
**Workstream gate:** **BLOCKED**. The six original Issue #2 acceptance criteria are listed separately below. No criterion is PASS.

## Status summary

| Criterion ID | Requirement | Status | Why the gate is not met |
|---|---|---|---|
| ISSUE2-AC-001 | Reproducible source inventory and line/record coverage report with hashes and exclusions | BLOCKED | Existing generator and historical summary exist, but no criterion-specific packet currently carries unedited current-commit output, exit code, exact complete source scope, and reviewer reproduction manifest. |
| ISSUE2-AC-002 | Every useful claim has exact provenance, confidence/evidence class, and a documented runtime/help consumer or reason not used | BLOCKED | PR #7 explicitly reports 0/71,588 units semantically dispositioned; no complete claim-by-claim provenance/consumer ledger is evidenced. |
| ISSUE2-AC-003 | End-to-end replay exercises real Botbrain decision paths with outbound actions safely intercepted; failures produce traces and regressions | BLOCKED | Existing replay tests include synthetic transcripts and simulated/fake transports; no qualifying full criterion trace shows historical source → live Botbrain code path → CommandGate → observed game response. Offline and live evidence must remain separate. |
| ISSUE2-AC-004 | Knowledge databases/help files updated only with supported, deduplicated information and maintain rollback/provenance | BLOCKED | The transferred source DB is structurally valid, but is the older source DB, not an enriched destination with source-to-record ingestion manifest, record-level provenance, rejects, repeat-run comparison, and rollback proof. |
| ISSUE2-AC-005 | Current test commands, results, commit SHA, offline progress, unresolved gaps, and live status recorded; no historical test result presented as current | BLOCKED | PR/Actions summaries exist, but the criterion packet still lacks the complete current-head commands, unedited output, exit codes and evidence manifest covering all required status dimensions. |
| ISSUE2-AC-006 | Completion only when offline criteria reach 100%; live verification separately evidence-based | BLOCKED | Current PR #7 description reports source accounting 0/71,588 (0.0%) and functional integration unmeasured; live verification is not established. |

## Criterion records

### ISSUE2-AC-001 — Source inventory and coverage report

- **Verbatim requirement:** "A reproducible source inventory and line/record coverage report exists, with hashes and explicit exclusions."
- **Status:** **BLOCKED**.
- **Evidence references (candidate/background evidence, not sufficient to pass):**
  - Generator: `scripts/build_evidence_inventory.py` at PR #7 head `499a8541a737eabca4a0f4ecaf866b67de74bd4`, blob `bfb36f9c7504c4a0b7f119f3917220e032a4cd84`.
  - Tests: `tests/test_evidence_inventory.py` at the same head, blob `d28646e8feec0a2b1d37493c41cb89e569579db4`.
  - Disposition schema: `project_knowledge/EVIDENCE_DISPOSITIONS.md` at the same head.
  - Historical CI artifact pointer: [PR #7 workflow run 52455414788](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52455414788), artifact `issue-2-evidence-inventory` ID `18116997224`. This is a historical candidate; its suitability/currentness and full contents are not yet revalidated into this packet.
  - Required new packet target: `project_knowledge/evidence/ISSUE2-AC-001/` (not yet present).
- **Exact sources involved:** `scripts/build_evidence_inventory.py`, `tests/test_evidence_inventory.py`, tracked inputs selected by its `ROOT_FILES` and `SOURCE_DIRS`, `project_knowledge/EVIDENCE_DISPOSITIONS.jsonl`, Git index at the exact reviewed commit.
- **Reproduction procedure to capture:** from the clean reviewed PR #7 checkout:
  ```bash
  python -m unittest discover -s tests -p 'test_evidence_inventory.py' -v
  python scripts/build_evidence_inventory.py --root "$PWD" --output /tmp/issue2-inventory.json
  sha256sum /tmp/issue2-inventory.json
  ```
  Capture the three commands' complete stdout/stderr and individual exit codes, `git rev-parse HEAD`, `git status --short`, generator version, inventory JSON, and source hashes in the criterion packet. Run the generator again from the same commit and compare JSON byte-for-byte.
- **Actual unedited output currently available:** PR #7's body records: `243 files`, `71,583 tracked file units`, `5 external discussion units`, `71,588 total units`, `0 parse failures`. This is a PR-authored historical summary, not raw stdout; no current-commit stdout/stderr/exit-code packet is attached here.
- **Expected vs observed:** expected: complete, reproducible enumeration of all in-scope sources with per-source SHA-256, unit counts, excluded/unavailable sources and reproducible coverage metrics. observed: generator/tests and a historical artifact pointer exist; exact current full output, repeated-run comparison and review packet are not attached. Therefore BLOCKED.
- **Timestamp/version:** assessment timestamp above; generator code ref `499a8541a737eabca4a0f4ecaf866b67de74bd4`. DB hash: not applicable to the repository-inventory calculation; external/local DB and unavailable files must still be recorded as exclusions, not silently omitted.
- **Reviewer explanation:** code presence and an old artifact pointer demonstrate an inventory mechanism, not that every source in the accepted scope is currently enumerated and reproducible. The absence of exact output, exit codes and a repeated-run manifest prevents acceptance.

### ISSUE2-AC-002 — Claim-level provenance and consumer disposition

- **Verbatim requirement:** "Every useful claim has exact provenance, confidence/evidence class, and a documented runtime/help consumer or reason it is not used."
- **Status:** **BLOCKED**.
- **Evidence references:** `project_knowledge/EVIDENCE_DISPOSITIONS.md`; expected machine ledger `project_knowledge/EVIDENCE_DISPOSITIONS.jsonl`; `project_knowledge/KNOWLEDGE_INTEGRATION_LEDGER.md`; inventory generator `scripts/build_evidence_inventory.py`; PR #7 [run 52455414788](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52455414788). Required packet target: `project_knowledge/evidence/ISSUE2-AC-002/` (not yet present).
- **Exact sources/tables/records involved:** every source unit from AC-001; every row in `EVIDENCE_DISPOSITIONS.jsonl`; implementation consumers in `dod_bot_pkg/`; database provenance records in the actual destination schema, once an enriched destination exists. No complete claim-level destination record set is currently evidenced.
- **Reproduction procedure:** after regenerating the inventory at a pinned commit, validate every disposition against the exact source hash and 1-based inclusive ranges using:
  ```bash
  python -m unittest discover -s tests -p 'test_evidence_inventory.py' -v
  python scripts/build_evidence_inventory.py --root "$PWD" --output /tmp/issue2-inventory.json
  python - <<'PY'
  import json
  p=json.load(open('/tmp/issue2-inventory.json', encoding='utf-8'))
  print(json.dumps({
      'accounted_units': p['semantic_disposition']['accounted_units'],
      'total_units': p['semantic_disposition']['total_units'],
      'unprocessed_units': p['semantic_disposition']['unprocessed_units'],
      'source_accounting_percent': p['semantic_disposition']['source_accounting_percent'],
      'useful_units': p['semantic_disposition']['useful_evidence_units_dispositioned'],
      'offline_verified_units': p['semantic_disposition']['functionally_integrated_units'],
      'unresolved_units': p['semantic_disposition']['unresolved_units'],
      'functional_integration_percent': p['semantic_disposition']['functional_integration_percent']
  }, sort_keys=True))
  PY
  ```
  Also verify every useful row has exact confidence/evidence class, provenance, consumer, runtime path, and evidence references before its status can become offline_verified. The current generator validates hash/range/overlap and required consumer/runtime/provenance/verification fields for offline_verified, but that validation alone cannot prove the consumer was actually exercised.
- **Actual unedited output currently available:** PR #7 body states exactly `0/71,588 (0.0%) semantically dispositioned`; functional integration and live verification were described as unmeasured. This is a historical PR description, not attached generator stdout. No claim-by-claim output exists in this criterion packet.
- **Expected vs observed:** expected: every unit receives a supported disposition, and every useful unit receives exact evidence class/confidence, source range, destination record or documented non-use reason, and specific consumer. observed: the reported disposition count is zero. BLOCKED.
- **Timestamp/version:** assessment timestamp above; generator code at `499a8541a737eabca4a0f4ecaf866b67de74bd4`; relevant issue snapshot [Issue #2](https://github.com/dolphinesquidhunter-star/Squishums/issues/2). DB hash: not applicable until a destination row is tied to a particular DB version.
- **Reviewer explanation:** a schema and validation script do not populate the semantic ledger. The reported 0% disposition figure directly contradicts acceptance.

### ISSUE2-AC-003 — End-to-end offline Botbrain replay and safe outbound interception

- **Verbatim requirement:** "End-to-end replay exercises real Botbrain decision paths with outbound actions safely intercepted; failures produce actionable traces and regression tests."
- **Status:** **BLOCKED**.
- **Evidence references (offline/simulation only):**
  - `dod_bot_pkg/replay_sim.py`, `tests/test_replay_and_simulation.py`, `dod_bot_pkg/brain.py`.
  - PR #7 head `499a8541a737eabca4a0f4ecaf866b67de74bd4`; PR #8 head `75ba973d7a07372813c2a518bb747915b0c2cef3`.
  - Candidate CI: [PR #8 run 52627922145](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52627922145). It is a targeted workflow, not a live-game trace.
  - Required packet target: `project_knowledge/evidence/ISSUE2-AC-003/` (not yet present).
- **Exact sources involved:** replay importer/runner in `dod_bot_pkg/replay_sim.py`; `BotBrain` in `dod_bot_pkg/brain.py`; outbound interception/CommandGate implementation and its tests (exact source/line references must be recorded in the packet); replay tests `tests/test_replay_and_simulation.py`; historical log input files and their SHA/ranges.
- **Reproduction procedure:** run from the exact PR commit and preserve full output/exit code:
  ```bash
  python -m unittest discover -s tests -p 'test_replay_and_simulation.py' -v
  python -m unittest discover -s tests -p 'test_repository_decision_integration.py' -v
  ```
  For criterion acceptance, additionally replay at least one hash-pinned historical source segment through the intended real offline Botbrain runtime path with outbound actions safely intercepted; export query results, decision trace, CommandGate allow/deny evaluation, captured/suppressed command, expected-versus-observed state, and mismatch/regression links into the evidence packet. Re-run the same input and compare traces deterministically. A simulated world or fake transport must be labelled SIMULATED and cannot be presented as replay of real historical-game evidence or as a live claim.
- **Actual unedited output currently available:** the source test file contains synthetic transcript entries, a fake transport, and a `SimulatedMudWorld`; e.g. test `test_directional_log_lines_replay_only_server_input` uses inline `ReplayHero` events and asserts zero issued commands; `test_escape_pocket_recovers_from_limbo_when_mapper_room_key_is_stale` uses a simulated world. This identifies existing test scope; it is not a run output. No complete run stdout/stderr, historical-input decision trace, CommandGate interception trace or expected-versus-observed outcome is attached to this criterion. A live game response is not required for AC-003 because this criterion is specifically about safe offline replay; any separate live-behavior claim requires its own live trace.
- **Expected vs observed:** expected: hash-pinned historical log data passes through the real offline Botbrain decision path, outbound actions are verifiably intercepted, and mismatches create actionable trace-backed regressions. Live response evidence is outside this offline criterion and must be separately recorded for any live claim. observed: offline simulation/test code exists; no complete historical-input → production Botbrain decision → CommandGate interception trace with result and regression evidence is attached. BLOCKED.
- **Timestamp/version:** assessment timestamp above; PR #7 code `499a8541a737eabca4a0f4ecaf866b67de74bd4`; PR #8 code `75ba973d7a07372813c2a518bb747915b0c2cef3`. Operational DB candidate SHA-256 `07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712`; this is not evidence of a runtime query.
- **Reviewer explanation:** fake transport and simulation are useful safety tests, but they are not substitutes for the criterion's requested replay of hash-pinned historical source through the real offline Botbrain decision path. Code presence and an aggregate CI result do not demonstrate the required end-to-end trace.

### ISSUE2-AC-004 — Supported DB/help updates, deduplication, rollback, provenance

- **Verbatim requirement:** "Knowledge databases/help files are updated only with supported, deduplicated information and maintain rollback/provenance."
- **Status:** **BLOCKED**.
- **Evidence references:**
  - Source database: private repository [`Squishums-private-data` database commit `e42f1c7631a68d5b62ea99683a9ded018a27c316`](https://github.com/dolphinesquidhunter-star/Squishums-private-data/commit/e42f1c7631a68d5b62ea99683a9ded018a27c316), path `dod_master.db`, 138,002,432 bytes, SHA-256 `07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712`.
  - Transfer/integrity run: [private DB Actions run 52630110130](https://github.com/dolphinesquidhunter-star/Squishums-private-data/actions/runs/52630110130); transfer and remote LFS re-fetch checks succeeded. This verifies transfer/integrity only.
  - Code candidates: PR #8 files `dod_bot_pkg/db.py`, `dod_bot_pkg/repository_knowledge.py`, `dod_bot_pkg/knowledge_access.py`, `project_knowledge/KNOWLEDGE_INTEGRATION_LEDGER.md`; PR #8 head `75ba973d7a07372813c2a518bb747915b0c2cef3`.
  - Required packet target: `project_knowledge/evidence/ISSUE2-AC-004/` (not yet present).
- **Exact source/database identity:** source DB `dod_master.db` at the private commit/hash above. Known domain tables requiring per-table evidence include `cartobot_rooms`, `cartobot_exits`, `cartobot_mobs`, `cartobot_items`, `cartobot_passages`, `mob_drops`, `shops`, and `shop_items`. The source snapshot recorded in the existing register is older than the Dec 28 Cartobot capture; `cartobot_passages`, `shops`, and `shop_items` were reported empty. No enriched destination DB commit/hash is currently evidenced.
- **Reproduction procedure:** fetch the exact private commit into an access-controlled environment; verify:
  ```bash
  sha256sum dod_master.db
  stat -c '%s %n' dod_master.db
  sqlite3 -batch -noheader dod_master.db 'PRAGMA integrity_check;'
  sqlite3 -batch -header -column dod_master.db "SELECT type,name FROM sqlite_master WHERE type IN ('table','view','trigger') ORDER BY type,name;"
  ```
  Then execute these domain-count queries individually and preserve every result (a missing-table error is evidence of a schema gap, not a zero count):
  ```sql
  SELECT COUNT(*) AS cartobot_rooms FROM cartobot_rooms;
  SELECT COUNT(*) AS cartobot_exits FROM cartobot_exits;
  SELECT COUNT(*) AS cartobot_mobs FROM cartobot_mobs;
  SELECT COUNT(*) AS cartobot_items FROM cartobot_items;
  SELECT COUNT(*) AS cartobot_passages FROM cartobot_passages;
  SELECT COUNT(*) AS mob_drops FROM mob_drops;
  SELECT COUNT(*) AS shops FROM shops;
  SELECT COUNT(*) AS shop_items FROM shop_items;
  ```
  Do not assume missing tables are zero-row tables. For ingestion acceptance, attach the per-source/hash/range → destination table/primary-key manifest, transformation and rejected-record report, provenance queries, per-domain source/destination counts, deterministic row checksums, and a second import run proving idempotence. Snapshot the original DB hash before/after and demonstrate rollback from a backup. The transfer workflow alone does not execute these ingestion tests.
- **Actual unedited output currently available:** the private Actions run and transfer workflow record file size/hash and `PRAGMA integrity_check = ok`; this is a transfer/integrity result only. No criterion packet currently contains the complete SQL output, destination DB hash, source-to-record manifest, reject reasons, per-domain counts, row checksums, repeat-run comparison, and rollback bytes. No enriched destination DB has been supplied in this record.
- **Expected vs observed:** expected: supported unique information stored with record-level provenance, no silent loss, reproducible counts, repeat-run idempotence and reversible updates. observed: source DB integrity/transfer verified, but it is not an evidenced enriched destination and required ingestion artifacts are missing. BLOCKED.
- **Timestamp/version:** assessment timestamp above; DB commit `e42f1c7631a68d5b62ea99683a9ded018a27c316`; SHA-256 above; PR #8 code head `75ba973d7a07372813c2a518bb747915b0c2cef3`.
- **Reviewer explanation:** structural integrity and successful transfer say nothing about deduplication, support, destination correctness, or rollback. Without destination records mapped to source evidence, this criterion cannot pass.

### ISSUE2-AC-005 — Current tests, results, commits, progress and live-status report

- **Verbatim requirement:** "Current test commands, results, commit SHA, offline progress percentages, unresolved gaps, and live status are recorded; no historical test result is presented as current."
- **Status:** **BLOCKED**.
- **Evidence references:** [PR #7](https://github.com/dolphinesquidhunter-star/Squishums/pull/7); [PR #8](https://github.com/dolphinesquidhunter-star/Squishums/pull/8); candidate run [52627922145](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52627922145); project status `project_knowledge/VERIFICATION_STATUS.md`; candidate criterion packet `project_knowledge/evidence/ISSUE2-AC-005/` (not yet present).
- **Exact sources involved:** exact tested code commit for each run, `.github/workflows/issue-2-evidence-checks.yml`, actual workflow step logs, `scripts/build_evidence_inventory.py`, `project_knowledge/EVIDENCE_DISPOSITIONS.jsonl`, and live-verification trace store (none linked here).
- **Reproduction procedure:** retrieve complete logs and metadata from the exact Actions run and compare the run's checked-out SHA with the current PR head; for local reproduction run all commands named in that workflow at the same commit, plus:
  ```bash
  python -m unittest discover -s tests -v
  python -m compileall -q dod_bot_pkg tests
  git diff --check
  git rev-parse HEAD
  git status --short
  ```
  Capture each command's stdout/stderr/exit code separately. Regenerate source and functional metrics from the disposition ledger at the same commit. Record live status as NOT VERIFIED unless a valid live trace exists.
- **Actual unedited output currently available:** the current register reports PR #8 run `52627922145` as a targeted run (66 tests across nine suites plus Python compilation), not a full-repository test run. PR #7's reported successful test run `52455414788` is tied to older code commit `53cca5867a935c2eb81a327fc99fef80c35a3310`. These are historical/candidate summaries; no complete raw logs plus exact individual command exit codes are stored in this criterion packet.
- **Expected vs observed:** expected: all current test commands/results on an identified commit; generated coverage metrics; every unresolved gap; live status with evidence or explicit not-verified result. observed: partial CI/test summaries and current commit references exist, but criterion-specific raw outputs/exit codes/coverage+live packet are not attached. BLOCKED.
- **Timestamp/version:** assessment timestamp above; PR #8 head `75ba973d7a07372813c2a518bb747915b0c2cef3`; PR #7 head `499a8541a737eabca4a0f4ecaf866b67de74bd4`; source DB SHA-256 as AC-004. CI run links preserve the historical commit identities in GitHub metadata.
- **Reviewer explanation:** a workflow summary is not a complete result record; a successful older commit is not evidence for a newer head. Current test invocations and coverage/live reporting still need the auditable packet.

### ISSUE2-AC-006 — 100% offline completion gate; separate live evidence

- **Verbatim requirement:** "Completion is reported only when the defined offline criteria reach 100%; live verification remains its own evidence-based status."
- **Status:** **BLOCKED**.
- **Evidence references:** Issue #2 acceptance/progress definition; PR #7 description; `scripts/build_evidence_inventory.py`; `project_knowledge/EVIDENCE_DISPOSITIONS.md`; PR #7 candidate CI run `52455414788`; required packet `project_knowledge/evidence/ISSUE2-AC-006/` (not yet present).
- **Exact sources involved:** full in-scope source set; complete JSONL disposition ledger; each useful source unit's provenance and exercised consumer evidence; current code/database commits; live runtime trace repository, if a live claim is made.
- **Reproduction procedure:** regenerate AC-001 inventory and AC-002 metrics at the exact current integration commit. Require source accounting = 100%, no unprocessed/ambiguous/conflicting units without an explicit justified safe/non-automatable terminal disposition, and functional integration = 100% of the eligible useful denominator with one reproducible exercised-consumer evidence reference per unit. Independently calculate live coverage from live-verified rows only; never infer it from offline coverage.
- **Actual unedited output currently available:** PR #7 body states `0/71,588 (0.0%)` source-accounted and functional integration/live verification `unmeasured`. This is a historical PR-authored status statement; regenerated current-head output is not attached. No independently verified live session/response trace is linked.
- **Expected vs observed:** expected: 100% source accounting and 100% eligible functional integration before offline completion; separate exact live-verification numerator/denominator and trace references. observed: 0.0% source accounting as last reported; functional integration unmeasured; live verification not evidenced. BLOCKED.
- **Timestamp/version:** assessment timestamp above; PR #7 code `499a8541a737eabca4a0f4ecaf866b67de74bd4`; PR #8 code `75ba973d7a07372813c2a518bb747915b0c2cef3`; source DB SHA-256 `07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712` is an older input, not a fully integrated destination.
- **Reviewer explanation:** current figures fail the defined 100% threshold. No live-game success may be inferred from offline replay or simulation.

## Global gate decision

**ISSUE #2 ACCEPTANCE GATE: BLOCKED.**

All six criteria are individually recorded. None is PASS. AC-002 and AC-006 have direct reported evidence of 0% source disposition/unmeasured functional integration. The remaining criteria are blocked because their criterion-specific raw artifacts and full verification chains have not been assembled or independently reproduced. Existing commits, populated tables, unit-test presence, green workflow summaries, and historical PR descriptions are not substitutes.

No source/database updates or live gameplay actions are authorized by this ledger. The source database remains the immutable transfer input; an enriched destination and its complete ingestion evidence must be created and separately hashed before any DB-update criterion can be reconsidered.
