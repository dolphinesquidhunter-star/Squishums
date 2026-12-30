# Issue #2 criterion-to-evidence ledger

Issue: [#2 — Integrate gameplay evidence into Botbrain with measurable coverage and replay verification](https://github.com/dolphinesquidhunter-star/Squishums/issues/2)

**Assessment timestamp (UTC, canonical):** 2026-12-30T02:12:29Z.
**Supplementary local timestamp:** 2026-12-29T21:12:29-05:00 [America/Detroit].
**Timestamp basis:** time service returned `2026-12-29T20:12:29-06:00`; converted to canonical UTC, then rendered in the declared `America/Detroit` zone. No historical timestamp has been backdated.
**Applicable standard:** [ACCEPTANCE_EVIDENCE_STANDARD.md](./ACCEPTANCE_EVIDENCE_STANDARD.md).
**Workstream gate:** **BLOCKED**. The six original Issue #2 criteria and fifteen additional AUDIT, INGESTION and RUNTIME INTEGRATION criteria are individually listed below (21 total). All are BLOCKED; none is PASS.

## Status summary

| Criterion ID | Workstream | Requirement | Status |
|---|---|---|---|
| ISSUE2-AC-001 | Original Issue #2 | Reproducible source inventory and line/record coverage report with hashes and exclusions | BLOCKED |
| ISSUE2-AC-002 | Original Issue #2 | Every useful claim has exact provenance, confidence/evidence class, and a documented runtime/help consumer or reason it is not used | BLOCKED |
| ISSUE2-AC-003 | Original Issue #2 | End-to-end replay exercises real Botbrain decision paths with outbound actions safely intercepted; failures produce actionable traces and regression tests | BLOCKED |
| ISSUE2-AC-004 | Original Issue #2 | Knowledge databases/help files are updated only with supported, deduplicated information and maintain rollback/provenance | BLOCKED |
| ISSUE2-AC-005 | Original Issue #2 | Current test commands, results, commit SHA, offline progress percentages, unresolved gaps, and live status are recorded; no historical test result is presented as current | BLOCKED |
| ISSUE2-AC-006 | Original Issue #2 | Completion is reported only when the defined offline criteria reach 100%; live verification remains its own evidence-based status | BLOCKED |
| AUDIT-AC-001 | AUDIT | Complete source inventory and explicit exclusion accounting | BLOCKED |
| AUDIT-AC-002 | AUDIT | Full source database schema and integrity audit | BLOCKED |
| AUDIT-AC-003 | AUDIT | Exact knowledge-domain and class/skill coverage | BLOCKED |
| AUDIT-AC-004 | AUDIT | Claim-level provenance and runtime/help consumer mapping | BLOCKED |
| AUDIT-AC-005 | AUDIT | Individual map and screenshot asset coverage | BLOCKED |
| INGESTION-AC-001 | INGESTION | Source-to-record ingestion traceability and rejection accounting | BLOCKED |
| INGESTION-AC-002 | INGESTION | Binary map/screenshot storage and location indexing | BLOCKED |
| INGESTION-AC-003 | INGESTION | Deterministic repeat-run idempotency | BLOCKED |
| INGESTION-AC-004 | INGESTION | Database update rollback and recovery | BLOCKED |
| RUNTIME-AC-001 | RUNTIME INTEGRATION | Runtime retrieval from the operational knowledge database | BLOCKED |
| RUNTIME-AC-002 | RUNTIME INTEGRATION | Retrieved knowledge demonstrably informs planner decisions | BLOCKED |
| RUNTIME-AC-003 | RUNTIME INTEGRATION | CommandGate evaluates and safely intercepts resulting actions | BLOCKED |
| RUNTIME-AC-004 | RUNTIME INTEGRATION | Character/account state and knowledge isolation | BLOCKED |
| RUNTIME-AC-005 | RUNTIME INTEGRATION | Inventory, identify, restriction and equipment reconciliation | BLOCKED |
| RUNTIME-AC-006 | RUNTIME INTEGRATION | Evidence-driven character progression and remort verification | BLOCKED |

## Criterion records

### ISSUE2-AC-001 — Source inventory and coverage report

- **Verbatim requirement:** "A reproducible source inventory and line/record coverage report exists, with hashes and explicit exclusions."
- **Status:** **BLOCKED**.

- **Evidence artifact path / durable reference:** `project_knowledge/evidence/ISSUE2-AC-001/` (not yet created); candidate inventory artifact from historical run 52455414788 is not current/raw evidence.
- **Actual unedited output / exit code:** No current-commit unedited inventory stdout/stderr or exit-code file is attached. The 243-file/71,588-unit figures above are historical PR-authored summary text, not raw command output.
- **Expected outcome:** Every in-scope source unit is inventoried with exact source identity/hash, unit type/count, parse state, explicit exclusion/unavailable status and deterministic coverage totals.
- **Evidence required:** Pinned inventory JSON; per-source hashes and counts; full external/untracked search records; exclusions; command/stdout/stderr/exit codes; repeated-run comparison; SHA-256 manifest.
- **Exact source files / records / assets:** `scripts/build_evidence_inventory.py`; `tests/test_evidence_inventory.py`; Git index/tree and listed gameplay/help/Cartobot/map files; Issue/PR discussion units; `EVIDENCE_DISPOSITIONS.jsonl`.
- **Current observed result:** PR #7 body reports 243 files, 71,583 tracked units, 5 external discussion units, 71,588 total units and zero parse failures. That is a historical authored summary, not current raw output.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local `2026-12-29T21:12:29-05:00 [America/Detroit]`; assessed from the user-designated starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004` and the preserved PR #9 branch history; final branch head is reported separately.

- **Evidence references (candidate/background evidence, not sufficient to pass):**
  - Generator: `scripts/build_evidence_inventory.py` at PR #7 head `499a8541a737eabca4a0f4ecaf866b67de74bd4`, blob `bfb36f9c7504c4a0b7f119f3917220e032a4cd84`.
  - Tests: `tests/test_evidence_inventory.py` at the same head, blob `d28646e8feec0a2b1d37493c41cb89e569579db4`.
  - Disposition schema: `project_knowledge/EVIDENCE_DISPOSITIONS.md` at the same head.
  - Historical CI artifact pointer: [PR #7 workflow run 52455414788](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52455414788), artifact `issue-2-evidence-inventory` ID `18116997224`. This is a historical candidate; its suitability/currentness and full contents are not yet revalidated into this packet.
  - Required new packet target: `project_knowledge/evidence/ISSUE2-AC-001/` (not yet present).
- **Exact sources involved:** `scripts/build_evidence_inventory.py`, `tests/test_evidence_inventory.py`, tracked inputs selected by its `ROOT_FILES` and `SOURCE_DIRS`, `project_knowledge/EVIDENCE_DISPOSITIONS.jsonl`, Git index at the exact reviewed commit.
- **Reproduction procedure:** From the pinned checkout run `python -m unittest discover -s tests -p 'test_evidence_inventory.py' -v`, then `python scripts/build_evidence_inventory.py --root "$PWD" --output /tmp/issue2-inventory.json`, then `sha256sum /tmp/issue2-inventory.json`; capture each command's unedited stdout/stderr and exit code, and run the generator again to compare output bytes.
- **Reproduction procedure (additional details):** from the clean reviewed PR #7 checkout:
  ```bash
  python -m unittest discover -s tests -p 'test_evidence_inventory.py' -v
  python scripts/build_evidence_inventory.py --root "$PWD" --output /tmp/issue2-inventory.json
  sha256sum /tmp/issue2-inventory.json
  ```
  Capture the three commands' complete stdout/stderr and individual exit codes, `git rev-parse HEAD`, `git status --short`, generator version, inventory JSON, and source hashes in the criterion packet. Run the generator again from the same commit and compare JSON byte-for-byte.
- **Actual unedited output currently available:** PR #7's body records: `243 files`, `71,583 tracked file units`, `5 external discussion units`, `71,588 total units`, `0 parse failures`. This is a PR-authored historical summary, not raw stdout; no current-commit stdout/stderr/exit-code packet is attached here.
- **Expected vs observed:** expected: complete, reproducible enumeration of all in-scope sources with per-source SHA-256, unit counts, excluded/unavailable sources and reproducible coverage metrics. observed: generator/tests and a historical artifact pointer exist; exact current full output, repeated-run comparison and review packet are not attached. Therefore BLOCKED.
- **Timestamp/version:** assessment timestamp above; generator code ref `499a8541a737eabca4a0f4ecaf866b67de74bd4`. DB hash: not applicable to the repository-inventory calculation; external/local DB and unavailable files must still be recorded as exclusions, not silently omitted.
- **Missing evidence:** current-commit inventory JSON; complete unedited command stdout/stderr and exit codes; clean-checkout reproduction; rerun byte-comparison; exact external/untracked-source search scope and results; evidence manifest.
- **Reviewer explanation:** code presence and an old artifact pointer demonstrate an inventory mechanism, not that every source in the accepted scope is currently enumerated and reproducible. The absence of exact output, exit codes and a repeated-run manifest prevents acceptance.

### ISSUE2-AC-002 — Claim-level provenance and consumer disposition

- **Verbatim requirement:** "Every useful claim has exact provenance, confidence/evidence class, and a documented runtime/help consumer or reason it is not used."
- **Status:** **BLOCKED**.

- **Evidence artifact path / durable reference:** `project_knowledge/evidence/ISSUE2-AC-002/` (not yet created); candidate inventory/workflow reference [run 52455414788](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52455414788) is not a populated disposition ledger.
- **Actual unedited output / exit code:** No raw disposition generator output is attached. The only recorded 0/71,588 figure is a historical PR-authored summary; no current JSONL disposition output was reproduced here.
- **Expected outcome:** Every useful claim has an exact source hash/range, confidence/evidence class, destination identity or justified non-use reason, provenance and specific runtime/help consumer; all unresolved units remain visible.
- **Evidence required:** Complete range/hash-bound disposition ledger; claim-level provenance and confidence; destination PK and consumer map; reproducible SQL/runtime traces; output/exit-code packet.
- **Exact source files / records / assets:** `EVIDENCE_DISPOSITIONS.jsonl`; `KNOWLEDGE_INTEGRATION_LEDGER.md`; inventory generator; `dod_bot_pkg/` consumer modules; destination DB provenance tables.
- **Current observed result:** PR #7 body reports 0/71,588 semantically dispositioned and functional integration unmeasured. This is a historical PR-authored summary, not a populated claim-by-claim packet.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local `2026-12-29T21:12:29-05:00 [America/Detroit]`; assessed from the user-designated starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004` and the preserved PR #9 branch history; final branch head is reported separately.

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
- **Missing evidence:** complete hash-bound disposition ranges; all useful-claim confidence/evidence classes; record-level provenance and consumer links; explicit duplicate/conflict/ambiguous/reject reasons; independently reproduced accounting output.
- **Reviewer explanation:** a schema and validation script do not populate the semantic ledger. The reported 0% disposition figure directly contradicts acceptance.

### ISSUE2-AC-003 — End-to-end offline Botbrain replay and safe outbound interception

- **Verbatim requirement (unchanged):** "End-to-end replay exercises real Botbrain decision paths with outbound actions safely intercepted; failures produce actionable traces and regression tests."
- **Status:** **BLOCKED**.
- **Expected outcome:** At least one hash-pinned historical source segment traverses the real offline Botbrain decision path and production CommandGate. The runtime database query and returned knowledge records, planner context/decision/rationale, CommandGate evaluation, and outbound action captured or suppressed at a deny-by-default boundary are recorded. No live network/game command is sent. Expected-versus-observed offline outcomes are asserted, mismatches produce actionable regression tests, and a repeat run produces a comparable trace. A live game response is not part of this offline acceptance criterion.
- **Evidence required:** Scenario ID/timestamp; source path/range/SHA-256; staging DB path/hash/schema; exact SQL/query and returned record IDs/values; Botbrain/planner context and decision trace; production CommandGate input/policy/allow-or-deny result; outbound suppression/capture log and zero-network-write proof; expected/observed state assertions; mismatch regression diff/test; unedited stdout/stderr, exit codes and SHA-256 evidence manifest. Synthetic and simulated inputs/transports must be explicitly labelled and cannot be presented as replay of real historical gameplay.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/ISSUE2-AC-003/` (not yet created); [PR #7](https://github.com/dolphinesquidhunter-star/Squishums/pull/7), [PR #8](https://github.com/dolphinesquidhunter-star/Squishums/pull/8) and [candidate targeted CI run 52627922145](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52627922145) are references for code/history only, not qualifying scenario evidence.
- **Exact source files / records / assets:** Historical gameplay log to be selected and hash-pinned; `dod_bot_pkg/replay_sim.py`; `dod_bot_pkg/brain.py`; production CommandGate/transport implementation under `dod_bot_pkg/`; `tests/test_replay_and_simulation.py`; `tests/test_repository_decision_integration.py`; staging database identified by SHA-256.
- **Reproduction procedure:** From a clean checkout of the pinned code commit, run:
  ```bash
  python -m unittest discover -s tests -p 'test_replay_and_simulation.py' -v
  python -m unittest discover -s tests -p 'test_repository_decision_integration.py' -v
  ```
  Then run the scenario-specific replay command against the selected hash-pinned historical input and staging DB using the real offline Botbrain decision path and production CommandGate wired to a deny-by-default recording/suppression sink. Preserve the exact SQL, returned record IDs, decision trace, gate decision, outbound capture, expected/observed assertions, stdout/stderr, exit code and hashes. Repeat from the same starting state and compare normalized trace hashes. The scenario-specific command cannot be finalized until the input segment and staging DB are selected and hashed.
- **Current observed result:** Existing test source contains inline synthetic transcript entries, fake transport and `SimulatedMudWorld`; `test_directional_log_lines_replay_only_server_input` uses inline `ReplayHero` events, while `test_escape_pocket_recovers_from_limbo_when_mapper_room_key_is_stale` uses a simulated world. These are code-scope observations, not raw run output. Historical workflow summaries report targeted replay/simulation tests, but no complete hash-pinned historical-input → real offline Botbrain → production CommandGate trace is attached.
- **Actual unedited output / exit code:** No criterion-specific stdout/stderr files or exit-code record are attached. Existing CI links are candidate summaries only; they do not expose a complete qualifying scenario trace.
- **Missing evidence:** Historical input hash/range; staging DB hash/schema; SQL results; real offline Botbrain decision trace; production CommandGate evaluation; outbound capture/suppression and zero-network-write proof; expected/observed assertions; actionable mismatch regression; deterministic repeat-run comparison; raw output, exit codes and evidence manifest.
- **Live verification separation:** A live game response is **not required** for AC-003. AC-003 is specifically an offline replay criterion. Live MUD connection, server response and live character state are separate live-verification evidence and cannot be inferred from offline replay. No live action is authorized or performed by this workstream.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local `2026-12-29T21:12:29-05:00 [America/Detroit]`. Code candidates are PR #7 `499a8541a737eabca4a0f4ecaf866b67de74bd4` and PR #8 `75ba973d7a07372813c2a518bb747915b0c2cef3`; source DB candidate SHA-256 `07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712` is not evidence of a runtime query.
- **Reviewer explanation:** Synthetic fixtures and generic CI summaries do not prove that historical source affected a real offline Botbrain decision or that production CommandGate safely evaluated and intercepted the resulting action. The required trace is absent, so AC-003 remains BLOCKED. Live response is intentionally excluded from this offline criterion.

### ISSUE2-AC-004 — Supported DB/help updates, deduplication, rollback, provenance

- **Verbatim requirement:** "Knowledge databases/help files are updated only with supported, deduplicated information and maintain rollback/provenance."
- **Status:** **BLOCKED**.

- **Evidence artifact path / durable reference:** `project_knowledge/evidence/ISSUE2-AC-004/` (not yet created); private source DB [commit e42f1c7631a68d5b62ea99683a9ded018a27c316](https://github.com/dolphinesquidhunter-star/Squishums-private-data/commit/e42f1c7631a68d5b62ea99683a9ded018a27c316) and [transfer run 52630110130](https://github.com/dolphinesquidhunter-star/Squishums-private-data/actions/runs/52630110130) prove source transfer/integrity only.
- **Actual unedited output / exit code:** No complete criterion packet contains raw ingestion SQL/output/exit codes. Prior transfer workflow logs support byte transfer and integrity only, not ingestion correctness.
- **Expected outcome:** Supported unique evidence is stored with source-level provenance, deduplication/reject explanations and repeatable reversible updates; destination DB/help state is demonstrably correct.
- **Evidence required:** Source/destination DB hashes; source-to-record manifest; SQL outputs; reject/duplicate report; provenance queries; deterministic checksums; repeat-run idempotency; rollback/restore proof and exit codes.
- **Exact source files / records / assets:** Private `dod_master.db` at commit `e42f1c7631a68d5b62ea99683a9ded018a27c316`; PR #8 `db.py` and `repository_knowledge.py`; source assets; staged destination DB.
- **Current observed result:** The source DB transfer and integrity check were previously recorded, but no enriched destination manifest, per-domain raw SQL, idempotency comparison or ingestion rollback packet is attached.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local `2026-12-29T21:12:29-05:00 [America/Detroit]`; assessed from the user-designated starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004` and the preserved PR #9 branch history; final branch head is reported separately.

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
- **Missing evidence:** enriched destination DB and hash; source-to-record/primary-key manifest; executable per-domain SQL output; rejected-record reasons; provenance checks; deterministic checksums; repeat-run idempotency comparison; rollback/restore proof.
- **Reviewer explanation:** structural integrity and successful transfer say nothing about deduplication, support, destination correctness, or rollback. Without destination records mapped to source evidence, this criterion cannot pass.

### ISSUE2-AC-005 — Current tests, results, commits, progress and live-status report

- **Verbatim requirement:** "Current test commands, results, commit SHA, offline progress percentages, unresolved gaps, and live status are recorded; no historical test result is presented as current."
- **Status:** **BLOCKED**.

- **Evidence artifact path / durable reference:** `project_knowledge/evidence/ISSUE2-AC-005/` (not yet created); [PR #8 candidate run 52627922145](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52627922145) is targeted CI only.
- **Actual unedited output / exit code:** No consolidated raw current-head test stdout/stderr and per-command exit-code packet is attached; existing CI summaries are limited/historical candidates.
- **Expected outcome:** Current tested commit, exact commands, tool versions, unedited test output/exit codes, current offline source-accounting and functional percentages, unresolved gaps and separate live status are all reproducible.
- **Evidence required:** Full current-head CI/local logs; exact workflow/run SHA; individual stdout/stderr/exit codes; coverage generator output; unresolved-gap register; live status evidence or explicit NOT VERIFIED.
- **Exact source files / records / assets:** `.github/workflows/issue-2-evidence-checks.yml`; current test files; inventory/disposition generator and ledger; PR run metadata/logs; live evidence store if any.
- **Current observed result:** Candidate PR #8 CI summary covers targeted tests at a prior head; PR #7 historical CI is on an older commit. Complete current-head raw test/progress packets are not attached.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local `2026-12-29T21:12:29-05:00 [America/Detroit]`; assessed from the user-designated starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004` and the preserved PR #9 branch history; final branch head is reported separately.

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
- **Missing evidence:** raw current-head test logs; exact commands/tool versions; separate stdout/stderr/exit codes; checked-out commit identities; regenerated progress output; unresolved-gap list; separate offline and live status evidence.
- **Reviewer explanation:** a workflow summary is not a complete result record; a successful older commit is not evidence for a newer head. Current test invocations and coverage/live reporting still need the auditable packet.

### ISSUE2-AC-006 — 100% offline completion gate; separate live evidence

- **Verbatim requirement:** "Completion is reported only when the defined offline criteria reach 100%; live verification remains its own evidence-based status."
- **Status:** **BLOCKED**.

- **Evidence artifact path / durable reference:** `project_knowledge/evidence/ISSUE2-AC-006/` (not yet created); [PR #7 candidate run 52455414788](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52455414788) is historical, not 100% integration evidence.
- **Actual unedited output / exit code:** No current regenerated metric output establishes 100% source accounting or functional integration; the historical 0/71,588 statement is not raw current output.
- **Expected outcome:** Offline completion is claimed only after 100% source accounting and 100% eligible useful-evidence functional integration with per-unit exercise evidence; live coverage is calculated separately from live traces.
- **Evidence required:** Complete inventory/disposition range ledger; full metrics output; per-useful-unit provenance/consumer traces; regression results; independent live numerator/denominator and live traces for any live claim.
- **Exact source files / records / assets:** Issue #2 progress formula; inventory and disposition scripts/data; all source manifests and consumers; runtime evidence packets; separately controlled live-verification records.
- **Current observed result:** Latest PR #7 description reports 0/71,588 source-accounted and functional integration/live verification unmeasured. No current independent 100% evidence exists.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local `2026-12-29T21:12:29-05:00 [America/Detroit]`; assessed from the user-designated starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004` and the preserved PR #9 branch history; final branch head is reported separately.

- **Evidence references:** Issue #2 acceptance/progress definition; PR #7 description; `scripts/build_evidence_inventory.py`; `project_knowledge/EVIDENCE_DISPOSITIONS.md`; PR #7 candidate CI run `52455414788`; required packet `project_knowledge/evidence/ISSUE2-AC-006/` (not yet present).
- **Exact sources involved:** full in-scope source set; complete JSONL disposition ledger; each useful source unit's provenance and exercised consumer evidence; current code/database commits; live runtime trace repository, if a live claim is made.
- **Reproduction procedure:** regenerate AC-001 inventory and AC-002 metrics at the exact current integration commit. Require source accounting = 100%, no unprocessed/ambiguous/conflicting units without an explicit justified safe/non-automatable terminal disposition, and functional integration = 100% of the eligible useful denominator with one reproducible exercised-consumer evidence reference per unit. Independently calculate live coverage from live-verified rows only; never infer it from offline coverage.
- **Actual unedited output currently available:** PR #7 body states `0/71,588 (0.0%)` source-accounted and functional integration/live verification `unmeasured`. This is a historical PR-authored status statement; regenerated current-head output is not attached. No independently verified live session/response trace is linked.
- **Expected vs observed:** expected: 100% source accounting and 100% eligible functional integration before offline completion; separate exact live-verification numerator/denominator and trace references. observed: 0.0% source accounting as last reported; functional integration unmeasured; live verification not evidenced. BLOCKED.
- **Timestamp/version:** assessment timestamp above; PR #7 code `499a8541a737eabca4a0f4ecaf866b67de74bd4`; PR #8 code `75ba973d7a07372813c2a518bb747915b0c2cef3`; source DB SHA-256 `07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712` is an older input, not a fully integrated destination.
- **Missing evidence:** 100% source accounting backed by every range disposition; 100% eligible useful-evidence functional integration backed by individual consumer traces; independently derived live numerator/denominator and qualifying live traces for any live claim.
- **Reviewer explanation:** current figures fail the defined 100% threshold. No live-game success may be inferred from offline replay or simulation.

## Additional workstream criteria — AUDIT, INGESTION and RUNTIME INTEGRATION

The following criteria are additive. They do not replace, combine, renumber or modify the six original Issue #2 acceptance criteria above. Each criterion is independently gated. A criterion remains BLOCKED until its own evidence packet exists and can be reproduced; documenting a requirement does not satisfy it.

### AUDIT-AC-001 — Complete source inventory and explicit exclusion accounting

- **Verbatim requirement:** "Every in-scope source unit must be inventoried with a content hash, exact unit coverage, and documented exclusions."

- **Status:** **BLOCKED**.
- **Expected outcome:** At a pinned repository commit, every in-scope tracked and discoverable source is represented exactly once in an inventory with path/source identity, SHA-256, byte size, unit type and count, parser status, and scope. External Drive/library items, databases, ignored/untracked sources, GitHub discussions and user-provided corrections must be enumerated or explicitly classified unavailable/excluded with reproducible search scope and reason. Inventory counts and reruns must be deterministic.
- **Evidence required:** Immutable inventory JSON and SHA-256; exact commit/tree SHA; source manifest; all untracked/ignored/external-source search scopes and raw results; explicit exclusions; tool versions; complete command/stdout/stderr/exit-code packet; repeated-run comparison; manifest hashing.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/AUDIT-AC-001/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** Git index/tree and working tree; scripts/build_evidence_inventory.py; source directories/root-file allowlist; GitHub Issue #2/PR #3 discussions; Drive/library sources and prior corrections as separately enumerated inputs.
- **Reproduction procedure:** From a clean checkout run `git rev-parse HEAD`, `git status --short`, `git ls-files -z`, `python scripts/build_evidence_inventory.py --root "$PWD" --output evidence/inventory.json`, `sha256sum evidence/inventory.json`, and run the generator a second time to `evidence/inventory-repeat.json`; compare the two JSON files byte-for-byte. Separately execute the documented searches for untracked/ignored and external sources, preserving exact scope, paging and unedited output.
- **Current observed result:** PR #7 historically reported 243 files, 71,583 tracked units, 5 external discussion units, 71,588 total units and zero parse failures. Its description also reported 0/71,588 semantically dispositioned. These are historical authored summaries, not attached raw output for the current assessment or proof of complete external-source scope.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Current pinned inventory output and hash; raw stdout/stderr/exit codes; exact repository and external search scopes/results; full ignored/untracked/database/user-correction manifest; deterministic rerun comparison; reviewable evidence packet.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** Historical counts are candidate references only. The inventory script and old workflow artifacts do not by themselves show that current scope is complete, especially for Drive/library, ignored local data and user corrections. No qualifying current evidence packet exists.

### AUDIT-AC-002 — Full source database schema and integrity audit

- **Verbatim requirement:** "The source database schema and integrity must be audited against a reproducible, hash-pinned snapshot."

- **Status:** **BLOCKED**.
- **Expected outcome:** The exact original and any proposed destination database are identified by immutable commit/path, byte size and SHA-256; SQLite version/schema version are recorded; integrity, tables/views/triggers/indexes, columns, keys, foreign keys, constraints and per-domain row counts are reproduced with raw SQL output. Missing expected tables must be reported as missing, not counted as zero.
- **Evidence required:** DB files or immutable private references; source/destination hashes and sizes; SQLite version; complete executable SQL file; unedited query output and exit codes; sqlite_master/schema exports; PRAGMA integrity_check and foreign_key_check; per-domain counts; manifest and reviewer reproduction instructions.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/AUDIT-AC-002/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** Private repository `Squishums-private-data`, commit `e42f1c7631a68d5b62ea99683a9ded018a27c316`, path `dod_master.db`; SHA-256 `07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712`; relevant tables include cartobot_rooms, cartobot_exits, cartobot_mobs, cartobot_items, cartobot_passages, mob_drops, shops and shop_items.
- **Reproduction procedure:** In an access-controlled checkout run `sha256sum dod_master.db`, `stat -c '%s %n' dod_master.db`, `sqlite3 --version`, `sqlite3 -batch -noheader dod_master.db 'PRAGMA integrity_check;'`, `sqlite3 -batch -noheader dod_master.db 'PRAGMA foreign_key_check;'`, and export `SELECT type,name,sql FROM sqlite_master ORDER BY type,name;`. Execute `PRAGMA table_info('<table>')` and an individual `SELECT COUNT(*)` for each expected domain table, preserving missing-table errors. Record all results, not a summary.
- **Current observed result:** The previous register recorded a 138,002,432-byte source DB, SHA-256 above, `PRAGMA integrity_check = ok`, 143 sqlite_master entries (142 table entries plus sqlite_sequence) and zero views. Those values are reported candidate results; the criterion-specific complete SQL output, SQLite version, foreign-key check, all schema details and per-table raw output are not attached here.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Access-controlled DB evidence packet with exact hashes, SQLite version, raw outputs and exit codes, full schema/index/trigger/FK export, per-domain SQL counts/results, exact missing-table reports and independent reproduction.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** A transfer hash and integrity_check do not constitute a complete schema or semantic database audit. The original DB is an older source snapshot and must not be treated as an enriched destination. Status remains BLOCKED.

### AUDIT-AC-003 — Exact knowledge-domain and class/skill coverage

- **Verbatim requirement:** "Required knowledge domains and exact class, skill, and archive coverage must be reconciled against authoritative sources."

- **Status:** **BLOCKED**.
- **Expected outcome:** Every required knowledge domain has an explicit source-derived expected count and exact destination count; class identity set matches the authoritative 13-class set; each class has complete SLIST/skill/level coverage; archive datasets are validated individually rather than by aggregate minimums; Cartobot rooms/exits/mobs/items/statistics and help/egg/command domains have source-to-database coverage and explicit gaps.
- **Evidence required:** Authoritative per-domain source manifest; SQL count/query results; exact class roster and per-class/skill/level matrix; per-archive-dataset counts; negative fixtures for missing class/skill/data/asset subsets; DB SHA/schema; raw test output and exit codes.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/AUDIT-AC-003/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** `dod_master.db`; PR #8 `dod_bot_pkg/brain.py::inspect_persistent_knowledge`; `dod_bot_pkg/db.py`; `dod_bot_pkg/repository_knowledge.py`; Cartobot site capture `knowledge/cartobot/site-capture/2026-12-28/`; authoritative help/class/archive source assets.
- **Reproduction procedure:** Run a source-derived per-domain manifest comparison against read-only SQL counts on the exact DB hash. Query each class and each skill/level group separately; compare exact expected identities rather than distinct-class totals. Query each archive dataset and Cartobot table separately. Run negative-fixture tests deleting one class, skill range, archive subset, and map subset and assert readiness fails with the exact missing domain.
- **Current observed result:** The prior register records the source DB snapshot as 43 areas, 2,511 rooms, 1,110 mobs and 638 items, with zero cartobot_passages, shops and shop_items and 25 mob_drops. PR #8 readiness notes expect 46 areas, 2,587 rooms, 1,243 mobs and 737 items plus specified map assets. Prior review also identified that code checks a total archive-record minimum and 13 distinct class strings but not exact roster/per-class coverage. These are candidate findings, not qualifying raw SQL/test output for this criterion.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Authoritative expected-count manifest; exact current DB SQL output; complete class roster and all skill-level comparisons; per-dataset source/destination reconciliation; passing negative assertions and raw outputs; refreshed destination DB hash.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** Aggregate totals and distinct class count can mask missing members or partial skill ranges. The recorded source DB is known to be behind the accepted site-capture counts. A code-level readiness threshold is not evidence that the real DB passes complete domain coverage.

### AUDIT-AC-004 — Claim-level provenance and runtime/help consumer mapping

- **Verbatim requirement:** "Every useful evidence claim must have exact provenance and a mapped runtime or help consumer."

- **Status:** **BLOCKED**.
- **Expected outcome:** Every useful evidence unit maps to exact source hash/range/record, evidence class/confidence, transformation, destination DB table and primary key (or explicit non-use/rejection reason), and a specific help/runtime consumer. Any offline-verified status must have an exercised, reproducible query-to-consumer trace; pending, ambiguous and conflicting claims stay visible.
- **Evidence required:** Complete JSONL disposition ledger; inventory source hashes; claim manifest with source ranges and class/confidence; DB PK/provenance queries; runtime consumer/source call graph; per-claim evidence references; raw validation output and exit codes.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/AUDIT-AC-004/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** `project_knowledge/EVIDENCE_DISPOSITIONS.jsonl`; `project_knowledge/KNOWLEDGE_INTEGRATION_LEDGER.md`; `scripts/build_evidence_inventory.py`; domain tables in `dod_master.db`; consumer modules under `dod_bot_pkg/`.
- **Reproduction procedure:** Regenerate inventory at a pinned commit; run the inventory tests and generator; validate every range against its source SHA and unit count; query every claimed destination primary key and provenance; require consumer + runtime path + verification for offline-verified rows; reconcile the useful denominator and unresolved ambiguity/conflict counts. Run a separate assertion that no `offline_verified` row lacks a query/consumer trace.
- **Current observed result:** PR #7's description reports 0/71,588 units semantically dispositioned and functional integration unmeasured. The schema/generator supports range/hash validation but this is not evidence of populated claim-by-claim dispositions or exercised consumers.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Populated, current, hash-bound disposition ledger; claim confidence/evidence class; destination PK mapping; consumer mapping; query traces; exact disposition metrics and raw output.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** The 0/71,588 historical reported status directly shows that the claim-level accounting/integration denominator was not populated at that time. A ledger schema is not an evidence ledger. BLOCKED.

### AUDIT-AC-005 — Individual map and screenshot asset coverage

- **Verbatim requirement:** "Every map and screenshot asset must be individually verified and associated with its correct world location."

- **Status:** **BLOCKED**.
- **Expected outcome:** Every expected DOT, SVG and PNG screenshot is listed individually with original source path, byte size, SHA-256, format, dimensions/resolution, successful read/open verification, area and room/location keys, and the corresponding database asset record. Missing, duplicate, orphaned, unreadable and ambiguously located assets are separately accounted for.
- **Evidence required:** Complete per-asset source/destination manifest; SHA-256 and stat output for each file; image metadata/dimension output; successful retrieval/open check; DB asset row IDs and location associations; duplicate/orphan checks; source hashes; unedited outputs/exit codes.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/AUDIT-AC-005/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** `knowledge/cartobot/site-capture/2026-12-28/`; PR #5/PR #6 merged map snapshot; any image/map asset tables in the destination DB and corresponding area/room keys.
- **Reproduction procedure:** Enumerate all expected assets from the pinned source tree; for each asset compute `sha256sum`, byte size and metadata using a deterministic image/SVG/DOT parser; open or decode the exact bytes; query the DB for its stored binary/hash and associated area/room; compare source and stored bytes; report missing, duplicate, orphan and ambiguous associations. Retain a line per asset and all command outputs.
- **Current observed result:** The prior register and PR descriptions report aggregate totals of 46 DOT maps, 46 SVG maps and 124 PNG screenshots. No individual asset manifest, per-file hashes/dimensions, byte-retrieval evidence or area/room association export is attached to this criterion.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Every-file manifest; per-asset hashes and metadata; retrieved-byte verification; DB record/area/room associations; missing/orphan/duplicate reports; raw output and exit codes.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** Aggregate file counts can include unreadable, duplicated or incorrectly associated maps. Screenshots cannot be accepted as covering locations without individual path/hash/location evidence.

### INGESTION-AC-001 — Source-to-record ingestion traceability and rejection accounting

- **Verbatim requirement:** "Every ingested source unit must map to its destination record, with transformations, rejects, duplicates, and exclusions accounted for."

- **Status:** **BLOCKED**.
- **Expected outcome:** Every destination row/binary record created or changed by ingestion maps to one or more exact source file hashes and source ranges/record IDs, named transformation/version, destination table and primary key. Every source unit is accounted for as inserted, updated, duplicate, rejected, conflicting or deliberately excluded with a documented reason. Source and destination counts reconcile by domain.
- **Evidence required:** Input source manifest and hashes; versioned ingestion manifest; source-range-to-destination-PK map; transformation version/config; pre/post counts; reject/conflict report; provenance SQL; raw stdout/stderr/exit codes; DB hashes and integrity outputs.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/INGESTION-AC-001/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** Original private DB `dod_master.db` at commit `e42f1c7631a68d5b62ea99683a9ded018a27c316`; Dec 28 Cartobot capture; PR #8 importer/storage code; proposed staged destination DB (not yet evidenced).
- **Reproduction procedure:** On a disposable copy, hash all inputs and baseline DB; run the documented ingestion command with manifest output enabled; export every source-to-record mapping and rejected row/reason; query counts and primary keys by domain; independently join source hash/range fields to retained records; compare source/destination counts and deterministic row checksums. Never mutate the original DB.
- **Current observed result:** The original DB was transferred and hash/integrity checked. PR #8 contains ingestion implementation candidates and test source, but no enriched destination DB hash or complete source-to-record manifest is attached. Transfer success is not ingestion evidence.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Staged destination DB/hash; per-source/per-record mappings; transformation versions; reject/duplicate/conflict manifest; full count reconciliation; provenance SQL and raw output; original source before/after hash.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** Without record-level mapping, omitted/rejected information and provenance cannot be independently explained. Successful file transfer and populated-table summaries are not evidence that ingestion is correct.

### INGESTION-AC-002 — Binary map/screenshot storage and location indexing

- **Verbatim requirement:** "Every map and screenshot asset must be stored byte-for-byte or through a verified transformation and indexed to the correct location."

- **Status:** **BLOCKED**.
- **Expected outcome:** Every expected source asset is stored byte-for-byte (or has an explicitly versioned/verified transformation) and retrievable by a stable asset key; each asset record carries source provenance, hash, media type, metadata and correct area/room/location associations. Database retrieval reproduces the same bytes/hash as the source.
- **Evidence required:** Per-asset source/destination hashes; DB asset primary keys and metadata; exact location associations; SQL retrieval/export commands; byte-for-byte comparison output; failed/missing/orphan association reports; DB hash and exit codes.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/INGESTION-AC-002/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** Cartobot DOT/SVG/PNG assets in `knowledge/cartobot/site-capture/2026-12-28/`; PR #8 binary storage schema/importer; staging DB asset tables.
- **Reproduction procedure:** For every expected asset, hash and read source bytes; query destination record by source/hash/key; export stored bytes to a temporary file; compare SHA-256 and size; decode SVG/PNG/DOT and verify metadata; join asset PK to its area/room relation and compare to source metadata. Assert exact equality or document any allowed transformation.
- **Current observed result:** PR #8 describes binary map-asset tables and contains importer/test code, and merged snapshot summaries report aggregate asset counts. No actual destination export, per-asset hash comparison or verified location-index query result is attached.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Actual populated destination asset records; every source→asset PK→location mapping; byte export/retrieval; hashes and dimensions; association and orphan assertions; complete raw output.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** Schema and test code do not prove the assets were ingested, retained intact, retrievable, or indexed to the correct world locations.

### INGESTION-AC-003 — Deterministic repeat-run idempotency

- **Verbatim requirement:** "Repeated ingestion from the same baseline and inputs must be deterministic and create no unintended duplicates or drift."

- **Status:** **BLOCKED**.
- **Expected outcome:** Starting from the same immutable baseline and same input hashes/configuration, two consecutive ingestion runs produce the same logical destination contents; the second run creates no unintended duplicate rows/assets, no count drift and no provenance loss. Stable idempotency keys and deterministic checksums are demonstrated.
- **Evidence required:** Baseline/input hashes; first- and second-run manifests/logs; per-table counts and deterministic PK/content checksums before/after each run; duplicate assertions; test assertions; stdout/stderr/exit codes; resulting DB hashes or normalized logical checksums.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/INGESTION-AC-003/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** PR #8 Cartobot importer and repository knowledge ingestion code; relevant tests in `tests/test_repository_knowledge.py` and knowledge assimilation tests; staging DB copy only.
- **Reproduction procedure:** Copy a hash-pinned baseline DB into two disposable staging instances; ingest identical hash-pinned source inputs once in instance A and twice in instance B; export per-domain row counts and deterministic logical checksums after each run; assert A-after-run-1 equals B-after-run-1 and B-after-run-2, and assert second-run inserted-row count is zero unless explicitly versioned updates are expected.
- **Current observed result:** PR #8 includes tests described as covering idempotence, but no unedited execution output, before/after DB hashes, row-checksum comparison or real staging repeat-run manifest is attached. No pass is inferred from test names or CI summaries.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Hash-pinned staging baseline/inputs; actual two-run logs and manifests; per-table counts/checksums; duplicate/insert assertions; raw test output and exit codes; independent repeat-run reproduction.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** Idempotency requires comparing resulting data, not merely finding an importer test or a success status. No repeat-run evidence packet currently supports this criterion.

### INGESTION-AC-004 — Database update rollback and recovery

- **Verbatim requirement:** "Every ingestion update must have a tested rollback that restores the exact prior database state."

- **Status:** **BLOCKED**.
- **Expected outcome:** Every ingestion/migration is reversible. A recoverable pre-update copy and relevant WAL/SHM state are preserved; forced failures at staged and final verification restore the exact prior database bytes/state or cleanly remove only newly created files; restore integrity and application reopen checks pass.
- **Evidence required:** Before/after DB and WAL/SHM hashes; backup manifest; fault-injection test inputs; unedited logs and exit codes; restored-byte comparisons; PRAGMA integrity_check after restore; app reopen/read-only verification; no-change proof for original DB.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/INGESTION-AC-004/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** Staging DB and importer/migration; existing main Drive import route and PR #10 final-verification rollback implementation are related candidates, not substitutes for knowledge-ingestion rollback.
- **Reproduction procedure:** On disposable staging DB, capture database/WAL/SHM hashes and copy backup; force failures before write, mid-ingest, after staged verification and during final verification; run rollback; compare restored hashes and query integrity; reopen via read-only DB API. Confirm original source database hash unchanged. Preserve separate evidence for each failure point.
- **Current observed result:** PR #10 describes a Drive database-import endpoint rollback fix and associated route test; it is not the same as an exercised rollback of PR #8's knowledge ingestion pipeline. No ingestion-specific restore trace or exact byte comparison is attached.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Ingestion-specific backups; failure-point logs; prior/after DB and sidecar hashes; restore command/exit codes; exact byte equality and post-restore integrity/reopen results.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** A separate HTTP import-route rollback test cannot establish that the knowledge importer restores its own destination database. The relevant path and failure points remain unverified.

### RUNTIME-AC-001 — Runtime retrieval from the operational knowledge database

- **Verbatim requirement:** "The real offline Botbrain must retrieve provenance-bearing knowledge from the configured operational database."

- **Status:** **BLOCKED**.
- **Expected outcome:** For a hash-pinned database and scenario, the actual Botbrain consumer opens the configured local database read-only, issues the documented query, retrieves the expected provenance-bearing record IDs/values, and supplies them to the relevant runtime context. Missing/ambiguous data fails safely and is observable.
- **Evidence required:** Runtime start/config log; DB hash/schema; exact SQL and query parameters; raw returned rows/PKs/provenance; consumer call trace; read-only/open-mode proof; missing-data negative test; timestamps, stdout/stderr/exit codes.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/RUNTIME-AC-001/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** `dod_bot_pkg/brain.py`, `dod_bot_pkg/db.py`, `dod_bot_pkg/repository_knowledge.py`, `dod_bot_pkg/knowledge_access.py`; staged/operational DB identified by hash.
- **Reproduction procedure:** Run the intended offline Botbrain with a hash-pinned populated DB and deterministic scenario; enable query logging; record each DB connection mode and exact query/parameters/result PKs; trace context construction to the actual consumer; run a missing-domain fixture and assert autonomous behavior blocks or safely degrades as specified. Preserve raw outputs and hashes.
- **Current observed result:** PR #8 adds knowledge repository and access modules and candidate tests. Prior independent review found `knowledge_access.py` lacked core runtime call sites and expected FTS tables in canonical schema at PR #8 head. No full runtime query/returned-record trace using the operational DB is attached.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Current code call-site trace; exact operational DB hash; SQL/query log and returned rows; read-only verification; planner/consumer context trace; fail-closed negative output and exit code.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** Code presence or a database row count does not show the running Botbrain can retrieve and use a fact. A separate review finding suggests part of the new access layer may not be connected to the core runtime.

### RUNTIME-AC-002 — Retrieved knowledge demonstrably informs planner decisions

- **Verbatim requirement:** "Retrieved knowledge must demonstrably inform the real offline planner decision and rationale."

- **Status:** **BLOCKED**.
- **Expected outcome:** A provenance-bearing retrieved fact is present in planner context and demonstrably affects a decision/ranking/rationale in the real offline Botbrain path. A control run with the fact absent or changed produces the expected contrast; unsafe/historical facts cannot override current authoritative observations.
- **Evidence required:** Scenario/input and DB hashes; SQL results; planner input/context serialization; decision/ranking/rationale; controlled A/B run outputs; source evidence class; CommandGate result for proposed action; regression assertions and exit codes.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/RUNTIME-AC-002/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** `dod_bot_pkg/planner.py`, `dod_bot_pkg/hunting.py`, `dod_bot_pkg/bosses.py`, `dod_bot_pkg/mapper.py`, repository knowledge query modules and staged DB.
- **Reproduction procedure:** Run a hash-pinned scenario twice from the same baseline: first with a verified source record available, second with that record removed or altered in a controlled clone. Capture retrieval and planner context, compare selected target/route/action and rationale, and assert only the intended evidence change explains the difference. Include negative controls for conflicting or historical-only facts.
- **Current observed result:** PR #8 describes archive telemetry and mob priors being added to hunting/planner/boss decision context and has offline integration test source. No complete query→context→decision A/B trace using the delivered DB with raw output is attached.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** DB rows and provenance; query log; actual context; A/B planner decision traces; conflict/historical precedence assertions; independent reproducible output and exit codes.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** A test name or statement that data is exposed to planner context does not prove a real retrieved fact affects a runtime decision. The causal A/B trace is absent.

### RUNTIME-AC-003 — CommandGate evaluates and safely intercepts resulting actions

- **Verbatim requirement:** "Evidence-backed proposed actions must pass through production CommandGate and be safely captured or suppressed offline."

- **Status:** **BLOCKED**.
- **Expected outcome:** Every action proposed from the evidence-backed planner passes through the production CommandGate path; gate policy and allow/deny rationale are logged; offline replay routes outbound actions only to a recording/suppression sink, proving zero live socket/transport writes. Any live execution claim additionally requires separate live server response evidence.
- **Evidence required:** Planner proposal ID; exact CommandGate source/version; gate input and policy result; captured outbound command and sink log; network-write counter/deny assertion; trace timestamps; raw test/runtime logs and exit codes; separate live trace only if live behavior is claimed.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/RUNTIME-AC-003/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** Production CommandGate and transport path in `dod_bot_pkg/`; Botbrain/planner; offline replay runner; scenario-specific tests.
- **Reproduction procedure:** Use a hash-pinned historical offline replay and real Botbrain/CommandGate implementation; connect its outbound boundary to a deny-by-default recording sink (not a mock replacement for CommandGate); assert each proposed command is evaluated, gate result matches policy, sink receives only approved-for-capture commands, network writes equal zero, and no live command is sent. Record full decision/gate/sink trace and exit code.
- **Current observed result:** Prior tests include simulated transport/isolation checks and assert zero issued commands for synthetic directional replay. No complete evidence-derived proposal→production CommandGate evaluation→recorded/suppressed action trace has been attached.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Actual proposed actions; production CommandGate trace; policy rationale; outbound sink logs; zero network-write assertions; historical input hash; raw results and exit codes.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** A fake transport or generic zero-command assertion does not prove the production CommandGate evaluated the evidence-derived action. Offline interception is required here; live game response is separate and not a substitute.

### RUNTIME-AC-004 — Character/account state and knowledge isolation

- **Verbatim requirement:** "Character-specific state and knowledge must remain isolated across accounts, characters, sessions, and restarts."

- **Status:** **BLOCKED**.
- **Expected outcome:** Character-specific state, inventory, skills, progression, learned observations and account/session context remain isolated across characters and databases according to explicit ownership keys. Switching character or reopening the process cannot expose another character's state or attribute one character's events to another.
- **Evidence required:** Schema keys/constraints and ownership mapping; two-or-more-character fixture manifest; query results per character; cross-access negative assertions; restart/reopen tests; session identity traces; exact DB hash, stdout/stderr and exit codes.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/RUNTIME-AC-004/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** Character state, session, inventory, skills, knowledge claims, learning and database repository tables; Botbrain login/character selection and DB APIs.
- **Reproduction procedure:** Create disposable database fixture with two distinct character identities and deliberately distinct rooms, inventory, skills, learned facts and progression. Query/switch/reopen under each identity; assert each sees only its own private state while intentionally global world evidence is labelled shared. Attempt cross-character reads/writes and assert rejection/isolation. Repeat after restart.
- **Current observed result:** Existing test descriptions cover some restart persistence and character state but no criterion-specific multi-character isolation manifest, cross-character negative output or exact schema-key analysis is attached.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Ownership schema and foreign-key proof; two-character source fixture and DB hash; per-character SQL outputs; cross-access rejection assertions; restart results and unedited exit-code packet.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** Persistence across restart is not the same as isolation between characters. Without adversarial cross-character tests and schema evidence, accidental state leakage cannot be ruled out.

### RUNTIME-AC-005 — Inventory, identify, restriction and equipment reconciliation

- **Verbatim requirement:** "Inventory and equipment decisions must reconcile current identify and restriction evidence without promoting unsupported historical leads."

- **Status:** **BLOCKED**.
- **Expected outcome:** Actual inventory/identify/consider evidence is reconciled against the knowledge catalogue and character-specific ownership. Historical item leads remain non-equip-eligible until current identify/restriction/level/class and equipment-slot checks authorize them. Conflicts, unknown items, duplicates and stale observations remain explicitly unresolved rather than silently replacing verified gear.
- **Evidence required:** Hash-pinned source event and DB item/observation records; character inventory/equipment SQL; provenance/confidence and timestamp; identify/consider outputs; restriction rules; planner/equipment eligibility trace; CommandGate result; positive and negative assertions; raw outputs/exit codes.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/RUNTIME-AC-005/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** `dod_bot_pkg` item catalogue, inventory parser, EquipmentManager and restriction checks; `cartobot_items`, help/class/skill and character inventory/equipment tables; hash-pinned scenario evidence.
- **Reproduction procedure:** In a disposable DB, seed only through the documented source-ingestion path with provenance; replay actual hash-pinned inventory/identify/consider observations through the parser; query character-owned inventory and knowledge leads; run equipment selection. Assert historical `needs_review` lead alone cannot equip; current valid identify can only equip if class/level/restriction/slot conditions pass; conflict/stale evidence fails closed.
- **Current observed result:** PR #8 descriptions say Cartobot item leads are marked `needs_review` and existing restrictions block their direct use; tests are described as preventing verified gear downgrade. No complete evidence-derived inventory/identify→DB→eligibility→equipment decision trace and raw assertion output is attached.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Actual source observation and hash; character-scoped inventory records; SQL/provenance results; identify/consider trace; exact restrictions/eligibility decision; positive/negative tests and raw output.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** A catalogue entry or test summary cannot show the character's real inventory was reconciled safely. This criterion requires a trace through current identity/level/restriction checks, not historical item metadata alone.

### RUNTIME-AC-006 — Evidence-driven character progression and remort verification

- **Verbatim requirement:** "Character progression and remort must be verified through earned, traceable state transitions rather than manually seeded checkpoints."

- **Status:** **BLOCKED**.
- **Expected outcome:** A continuous, evidence-backed progression scenario derives level/XP/state changes from actual parsed game responses or a clearly labelled deterministic offline game model driven by real progression rules—not manually seeded level checkpoints. The trace demonstrates XP/combat/quest or other progression inputs, state transitions, skill/class eligibility, level milestones and remort decision/eligibility; offline and live evidence are separately labelled.
- **Evidence required:** Scenario/source hash and provenance class; starting character state; XP/event/response inputs; progression formulas/rules/version; each state transition with before/after SQL rows; planner and CommandGate traces; skill/class/remort eligibility; expected/observed assertions; repeatability; raw stdout/stderr/exit codes. Live progression claims additionally require independently observed game responses.
- **Evidence artifact path / durable reference:** `project_knowledge/evidence/RUNTIME-AC-006/` (not yet created; no qualifying evidence artifact is currently attached). Candidate source paths are listed below and are not acceptance evidence by themselves.
- **Exact source files / records / assets:** Character state/XP/progression/skills/remort modules, Botbrain event parser/planner/CommandGate, relevant tests and scenario logs; DB hash and character ownership key.
- **Reproduction procedure:** Use an isolated test DB and run a continuous progression scenario from a known starting state, feeding hash-pinned real historical event sequences or a clearly labelled deterministic server model through the actual parser and progression logic. Do not write level checkpoints directly. Capture each earned XP and state mutation, assert each milestone is reached only through earned progression, validate skill/class and remort rules, and repeat from the same initial hash. For a live claim, run a separately authorized bounded live scenario and attach independent server-response evidence.
- **Current observed result:** The previous independent review identified `test_09_offline_progression_lv1_to_100_and_dualclass_remort` as manually writing levels 1, 10, 25, 50, 75, 80, 90 and 100, seeding seven Warrior skills and using a fake transport. That is a checkpoint-planning fixture, not continuous earned progression. No qualifying progression trace or raw test output is attached.
- **Actual unedited output / exit code:** No criterion-specific unedited stdout/stderr and exit-code artifact is attached. Historical summaries or code excerpts are candidate context only, not a reproduced result.
- **Missing evidence:** Continuous XP/event-driven trace; no-manual-level-seed assertion; before/after state rows and provenance; earned milestone output; skill/class/remort rules and assertions; actual decision/gate trace; raw logs/exit codes; separate live evidence if a live claim is made.
- **Assessment timestamp/version:** UTC `2026-12-30T02:12:29Z`; supplementary local time `2026-12-29T21:12:29-05:00 [America/Detroit]`. This is a documentation assessment of evidence on the PR #9 workstream continued from starting commit `80e3533eae06ab9dbc6f2aaaf776c57a495df004`; no new functional result is implied by this record.
- **Reviewer explanation:** A fixture that writes the target levels tests planning at those checkpoints but cannot demonstrate that Squishums earns XP, advances levels, validates skills or remorts correctly. No continuous evidence-driven progression evidence is currently supplied.


## Functional implementation progress — 2026-12-30

This progress record supplements the 21 original criterion records above. It does not replace their requirements or promote any criterion to PASS. Work was carried out on a separate branch from PR #9's exact documented baseline.

### Working revision and isolation

- PR #9 baseline: \`6a268363c9425732de23a8c7d5a7cab251cd544e\`.
- Isolated feature branch: \`chatgpt/issue2-functional-work-2026-12-30\`.
- Functional work revision: \`1426284eec5d8769682df1e0eb5df7215592324b\`.
- Compare against PR #9 starting head: 18 commits ahead, 0 behind, 10 changed files.
- PR #9 remains separate; no rebase, merge, PR #9 branch update, main update, live MUD action or source-capture edit was performed.
- The original operational source DB was opened read-only. The ingestion output was written only to the isolated destination path. The before-ingestion copy is byte-identical to the source DB.

### AUDIT evidence now available

The mounted-source inventory contains 13 individually hashed artifacts, including the operational DB, Cartobot candidate archive/database, audit reports, prior ingestion evidence and runtime probes. The public Squishums tree at the PR #9 baseline contains 424 entries and was not truncated. The private \`Squishums-private-data\` repository itself returned GitHub API 404 to the connected GitHub identity, and unmounted Google Drive data was not visible in the mounted inventory. Those inaccessible locations are **unknown / not enumerated**, not empty.

Read-only SQLite results:

| Database | SHA-256 | User tables | Indexes | Integrity | FK violations |
|---|---|---:|---:|---|---:|
| Original operational source | \`07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712\` | 142 | 181 | \`ok\` | 0 |
| Cartobot candidate capture DB | \`b7da0ee71d3d3f27e2d3add90654aea854af995c34601f025bbb96703e89574b\` | 146 | 190 | \`ok\` | 0 |
| Isolated destination after repeat run 2 | \`9d063b45b4ca32783ef53cadc5ad1b9f8e359256a3526615d75b87d26c8b5f43\` | 148 | 193 | \`ok\` | 0 |

The audit enumerated every table/schema object within each accessible DB file, including zero-row tables. The accessible operational table counts include: \`help_topics=938\`, \`skills=1,371\`, \`quest_catalog=71\`, \`mob_drops=25\`, \`items=29\`, \`npc_instructions=8\`, \`shops=0\`, and \`shop_items=0\`. Empty shop tables mean no recorded shop/price answer is available; no shop data or prices are invented.

### INGESTION evidence now available

The one-time local ingestion populated the isolated destination with 20,412 records across 10 datasets and 185 binary assets. Dataset inserts were: areas 46; discrepancies 9,145; exits 6,524; items 735; mobs 888; passages 2; rooms 2,587; snapshots 1; knowledge claims 242; claim evidence 242. Source-to-record mappings: 20,412 on first import. Rejected records: 0. Asset hash failures: 0. The two repeat runs each inserted 0 records, left all 20,412 records unchanged, left all 185 assets unchanged, and reported zero rejections. The first repeat also completed 185 `knowledge_assets` source-to-record mapping rows that were absent from the initial 20,412-line source-to-record export; the complete mapping count became 20,597 and remained 20,597 on the second repeat. This repaired the initial manifest's missing asset mapping references without duplicating asset payloads. The append-only `issue2_ingestion_runs` journal records each run; the SQLite file SHA therefore changed across runs. The evidence supports logical payload idempotency after the asset-map reconciliation, not byte-for-byte database-file idempotency. The destination integrity check was \`ok\`; foreign-key violations were 0.

The first-run source-to-record manifest SHA-256 is \`839fd951fff36cf9e6c61eb23ceec5594e38013dd0261cda1259927cdae27179\`. The repeat manifest SHA-256 is \`aeab107cf1d7a60754a24c15470776c78d3a964c4a6069311cf8ea6c7efd8b23\`. The captured Cartobot snapshot source commit is \`ee049946d13251d06a79de257c8b28b8f6c91b43\`, and its snapshot SHA-256 is \`3464bc6d426c1f070118385d3e390e46a6235d675e4b2496d674af6ac876b517\`.

Asset coverage includes 124 PNG screenshots and 60 DOT/SVG map assets. 166 distinct content hashes were observed among 185 assets; repeated hashes are deduplicated by content hash while each source reference remains in the manifest. Important unresolved location gaps: 1 aggregate map is not area-specific; 60 vector/diagram assets are area-level without exact room association; no binary asset is yet proven to link to a canonical local room; 15 assets lack dimensions. Among 6,524 archived exits, 178 are incomplete. The reconciliation report records **zero matching local rooms and zero matching local exits**, and 6,380 archived exit observations lack a matching local exit. Therefore archive routes remain evidence-only and are not inserted into the operational navigation graph or authorized for movement.

Rollback source: the immutable pre-ingestion copy has SHA-256 \`07ce7c30e940f35a3e21f72ca13df5bc44af034047af88476583fbc03fe43712\`, identical to the original DB. Rollback instructions are to stop all consumers and restore/copy that backup only to the isolated destination path. The original source DB and capture archive are not rollback targets and must never be overwritten. Rollback itself has not been executed.

### RUNTIME implementation and reproducible tests

The functional branch adds a read-only \`PersistentKnowledgeStore\` sidecar path to Botbrain. Configuration is via \`DOD_PERSISTENT_KNOWLEDGE_DB\` or \`--persistent-knowledge-db\`; it is separate from the operational DB, opens SQLite with \`mode=ro\` / \`query_only=ON\`, rejects aliasing the operational DB path, and closes the owned connection at shutdown. The adapter exposes provenance-tagged retrieval for areas, rooms, mobs, items, drops, shops/prices, help topics, skills/spells/classes, quests, trainers, maps/assets and evidence-only historical routes.

Planner integration retrieves contextual archive information and uses historical mob-risk caution only after current live safety exclusions, operational avoid rules, XP/minute and current consider verification. It is only a secondary tie-break; it cannot hard-exclude a mob or authorize a route. A synthetic planner-target test passes the selected target through the production \`CommandGate.send\` method to a capture sink, with no MUD transport.

Inventory/equipment changes add per-character \`character_inventory_snapshots\` and \`character_inventory_events\` tables. Authoritative inventory/equipment command responses are saved with response SHA-256, timestamp and evidence-source label. Snapshot diffs are explicitly non-causal; a changed item is not automatically described as a purchase, sale, loot, consumption, destruction, disarm, mob pickup or recovery. Complete equipment output reconciles changed/absent slots; unheaded/partial output cannot clear them. Synthetic tests cover Alice/Bob character isolation, snapshot idempotency/deltas, changed/absent slots, empty inventory and item removal. Cause-specific lifecycle reconciliation remains incomplete.

**Latest exact-head GitHub Actions run:** [52674699064](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52674699064), job \`163014080684\`, checked out exact head \`1426284eec5d8769682df1e0eb5df7215592324b\`, completed \`success\`. Commands and unedited test result:

\`\`\`text
python -m unittest discover -s tests -p 'test_persistent_knowledge.py' -v
Ran 11 tests ... OK

python -m unittest discover -s tests -p 'test_config.py' -v
Ran 6 tests ... OK

python -m unittest discover -s tests -p 'test_equipment.py' -v
Ran 10 tests ... OK

python -m unittest discover -s tests -p 'test_command_gate.py' -v
Ran 3 tests ... OK

python -m unittest discover -s tests -p 'test_brain.py' -v
Ran 6 tests ... OK

python -m py_compile dod_bot_pkg/config.py dod_bot_pkg/db.py dod_bot_pkg/brain.py dod_bot_pkg/planner.py dod_bot_pkg/persistent_knowledge.py dod_bot_pkg/equipment.py tests/test_persistent_knowledge.py tests/test_equipment.py
exit 0

git diff --check origin/main...HEAD
exit 0
\`\`\`

All test commands, compilation and whitespace checks passed. These are synthetic/offline unit and subsystem-integration tests. They do **not** prove a hash-pinned historical log has traversed the complete production Botbrain loop, real DB sidecar, actual decision trace, and deny-by-default CommandGate in one replay run. No live game session was used.

### Criterion-by-criterion status after this increment

All statuses remain **BLOCKED**; none is PASS.

| Criterion group | Evidence progress | Why it remains BLOCKED |
|---|---|---|
| ISSUE2-AC-001 | Mounted inventory and per-DB schema audits exist with hashes and explicit external access boundary. | Not every source location/private repository/Drive artifact is accessible or enumerated; whole-source coverage not complete. |
| ISSUE2-AC-002 | Operational tables and persistent archive retrieval domains were measured; runtime consumers were added for planner context. | No complete claim-by-claim accounting across every in-scope source unit and decision/help consumer. |
| ISSUE2-AC-003 | Synthetic planner→CommandGate capture test and simulation tests exist. | No complete hash-pinned historical source replay through the actual full Botbrain runtime path with expected/observed results and trace. |
| ISSUE2-AC-004 | Isolated destination contains 20,412 records and 185 assets, with provenance, manifests, zero rejections, repeat checks and rollback backup. | Map/room reconciliation is incomplete; unsupported/conflicting/unmatched evidence is not yet fully reconciled; rollback not executed. |
| ISSUE2-AC-005 | Exact head, tests, raw Actions log, commit and evidence manifest hashes are recorded. | Full issue-wide progress percentages, all source-accounting coverage, and live status not complete. |
| ISSUE2-AC-006 | Offline/live separation remains explicit. | Offline completion is well below 100%; live evidence is not provided or attempted. |
| AUDIT-AC-001 | 13 mounted artifacts individually inventoried; public repository tree enumerated. | Private repo and unmounted Drive sources are inaccessible through current connection; cannot claim full corpus accounting. |
| AUDIT-AC-002 | 142 source DB tables, 181 indexes, integrity \`ok\`, 0 FK violations; capture DB audited. | DB file audit is not a complete audit of all source materials or every semantic record. |
| AUDIT-AC-003 | Key operational domain table counts measured; runtime queries added. | Domain completeness/cross-reference quality and all help/class/skill coverage not proven exhaustively. |
| AUDIT-AC-004 | Sidecar provenance and planner consumer integration implemented and unit-tested. | Not every useful claim has a documented actual consumer and full decision trace. |
| AUDIT-AC-005 | 185 hashed binary assets, screenshot/map type counts and location gaps measured. | Exact room/area association is incomplete; one aggregate map unresolved, dimensions missing for 15 assets. |
| INGESTION-AC-001 | 20,412 records mapped, 0 rejected, first/repeat manifests and raw outputs exist. | Some record conflicts/ambiguities and corpus-wide sources remain unresolved; full provenance review incomplete. |
| INGESTION-AC-002 | 185 assets stored with hashes and retrieval checks. | Exact room-level links are not yet supported; no evidence all external maps/screenshots are available. |
| INGESTION-AC-003 | Two repeat runs inserted 0 rows/assets and reported identical counts. | Need a committed independent full DB comparison and recovery evidence across all source changes. |
| INGESTION-AC-004 | Immutable pre-import backup and written restore instructions exist. | Restore has not been exercised end-to-end. |
| RUNTIME-AC-001 | Read-only sidecar, BrainBot wiring and retrieval APIs; synthetic tests pass. | Current CI uses synthetic fixtures, not a checked-in verified production sidecar snapshot with complete SQL provenance evidence. |
| RUNTIME-AC-002 | Production planner ranker consumes historical guidance as a secondary tie-break; regression tests prove precedence. | Full decision/reasoning trace across all domains and real historical replay not demonstrated. |
| RUNTIME-AC-003 | Production CommandGate capture sink is exercised by synthetic planner-selection test; existing CommandGate suite passes. | Full Botbrain end-to-end replay with prove-zero-network/write and actual raw trace still missing. |
| RUNTIME-AC-004 | Sidecar is distinct/read-only; character inventory events are character-keyed; Alice/Bob isolation test passes. | Full multi-character operational DB session isolation and sidecar ownership tests not all covered. |
| RUNTIME-AC-005 | Inventory/equipment snapshots now persist and reconcile positive observed changes; 10 equipment tests pass. | Cause-specific reconciliation for purchase/sale/loot/consume/destroy/disarm/mob pickup/death/recovery and safe gear replacement remains incomplete. |
| RUNTIME-AC-006 | Existing progression tests remain in suite but not claimed as proof. | Continuous earned XP/level/class/remort scenario without manually seeded checkpoints is not implemented/evidenced. |

### Remaining work / explicit stop conditions

- Do not merge this branch or PR #9, and do not change main without explicit authorization.
- Do not configure the sidecar in a live character environment until the operator verifies the path points to the isolated destination and confirms backups.
- Do not merge captured routes into operational room exits until a defensible room-vnum reconciliation exists.
- Do not label inventory deltas by cause without explicit server-response evidence.
- Obtain access to the complete private repository and any missing Drive/capture materials before claiming complete source accounting.
- Build and run a real hash-pinned historical Botbrain replay into a network-deny capture sink; compare expected/observed outcomes and preserve raw trace.
- Extend gear lifecycle handling and progression tests before reconsidering RUNTIME-AC-005/006.
- Execute a restore exercise on a disposable copy before treating rollback as verified.

### Superseding database/repository population measurement — 2026-12-30

This measurement supersedes the earlier 0-row/0%-accounted database-index statements in the older progress entries. It is a new, separately generated merged database artifact; it does **not** turn the 21 acceptance statuses into PASS.

**Inputs and isolation**

- Original supplied operational DB SHA-256: `9d063b45b4ca32783ef53cadc5ad1b9f8e359256a3526615d75b87d26c8b5f43`.
- Earlier read-only indexed copy SHA-256: `852bed0fd7d3697dd26a3b7af23e560a5500663a8c8ae8c6ec2de5eef063d012`.
- Repository/all-branch index artifact source run: [52682088579](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52682088579), exact checkout commit `027f7e5508e32ca5d58c94960ce2091e3f73604f`. The later functional branch commit adds runtime exit/dashboard retrieval and regression coverage; a subsequent all-branch run is being executed against that newer head.
- The merged DB was created as a separate output using SQLite backup. The earlier indexed input and original supplied DB remain unchanged. No live MUD request or action was performed.

**Actual merged DB coverage**

- Database source index: **156 tables; 212,118/212,118 rows text-indexed; 0 unaccounted/empty rows**.
- Embedded database BLOBs: **370 values stored and 370 hash/size-verified**.
- Repository index: **5,762 source/file/archive-member manifests; 711 unique exact-byte blobs; 36,141 text/binary-descriptor chunks and FTS rows**.
- Git coverage: **15 refs, 14 distinct commit IDs**, including the active functional branch, `origin/main`, the Cartobot restore/site-capture branches, Knowledge/Audit, Issue #2 branches and other discovered public refs. Every ref has a complete tracked-file manifest; shared commit tips still have separate ref-path manifests.
- Cartobot archive: **195 source files; 22,017 source units; 5,992 immutable source records** across areas, rooms, mobs, items, death rooms, unexplored-exit rooms and dashboard data.
- Current Cartobot snapshot materializations: 46 areas; 2,587 rooms; 888 current snapshot mob rows added to the retained earlier 1,110 rows; 737 current snapshot item rows added to the retained earlier 638 rows; 2 passages; and 6,524 snapshot-scoped exit observations preserved separately so older operational exit IDs/values are not overwritten.
- Binary visual assets: **185/185** exact-byte assets preserved — 15 DOT maps, 46 SVG maps, 124 screenshots. Each has a SHA-256, byte size, type and source path.
- Current historical dashboard source remains explicitly dated **2026-12-28** and marked historical/not-current: 33,123 player kills, 76 player deaths, 2,587 rooms mapped, 1,687,213 total room visits, 1,336 map-marked death rooms, 1,309 danger-flag rooms, 144 unexplored exits, 41 mob deaths, 127 mob flees and 20,098 mob wins. Player deaths and mob deaths are separate counters. Character skill names/learned percentages remain expressly excluded.
- Search smoke tests returned matches for `ankheg`, `hobgoblin`, `fireball`, `death`, `quest`, `map` and `shargugh`; domain FTS contains 4,258 documents.
- Verification: `PRAGMA integrity_check=ok`; **0 foreign-key violations**; 0 repository blob hash failures; 0 map asset hash failures; complete database-row, embedded-BLOB, active-branch and all-ref manifest accounting.

**Runtime exposure now added**

- `KnowledgeRepository.get_room_telemetry()` returns the captured room name, area, exits, visits, flags, source URL, snapshot ID and death/unexplored markers as historical evidence.
- `get_exit_observations()` retrieves separate per-exit snapshot rows, with a fallback to exact room-record exit strings for older imports. They remain historical/unverified and cannot authorize movement.
- `get_status()` exposes the dated Cartobot dashboard as a historical snapshot, not current player/account state.
- TaskPlanner includes current-room exit observations and enriched room telemetry in its knowledge context. Current live state, verified local exits, consider/safety checks and CommandGate retain authority.

**Acceptance remains BLOCKED**

The prior raw-row accounting gap is now measured at 100% for this supplied DB snapshot. This is not the same as 100% semantic claim disposition or 100% integration into every consumer. The remaining gates still require a full claim-by-claim source-to-consumer disposition, replay of a hash-pinned historical source through the production BotBrain path with outbound actions intercepted, proof of per-character/account isolation, equipment lifecycle and progression acceptance, rollback exercise, and separate live verification. The previously inaccessible private repository/Drive sources remain unknown/not enumerated, not empty. All 21 original/additive criterion statuses therefore remain BLOCKED pending their own required evidence packets.

## Global gate decision

**OVERALL ACCEPTANCE GATE: BLOCKED.**

All six original Issue #2 criteria and fifteen additional workstream criteria (five AUDIT, four INGESTION, six RUNTIME INTEGRATION) are individually recorded: 21 criteria total. Every criterion is BLOCKED. None is PASS. Earlier snapshots reported zero source disposition/unmeasured integration; the superseding 2026-12-30 measurement now accounts for all 212,118 source rows in the supplied merged DB, but claim-level disposition and end-to-end functional integration remain BLOCKED. The remaining criteria are blocked because their criterion-specific raw artifacts and full verification chains have not been assembled or independently reproduced. The additional workstream criteria now have partial functional implementations and synthetic test evidence on a separate feature branch, as detailed in the functional progress record above. Existing commits, populated tables, green workflow summaries, and synthetic unit tests are not substitutes for each criterion's full required evidence.

No source/database updates or live gameplay actions are authorized by this ledger. AC-003 is strictly an offline replay criterion: a live server response is not required to pass it. Live verification is separate and must never be inferred from offline evidence. The source database remains the immutable transfer input. An isolated enriched destination now exists with independent hashes, manifests and repeat-run results; DB-update criteria remain blocked pending complete source accounting, location reconciliation, restore exercise and criterion-specific verification.
