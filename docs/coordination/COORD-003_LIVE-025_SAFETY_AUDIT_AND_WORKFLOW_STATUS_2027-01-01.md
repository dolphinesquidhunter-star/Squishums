# COORD-003 — LIVE-025 Safety Audit and Workflow Status Update
**Date:** 2027-01-01
**Source report:** User-uploaded `COORD-003 Independent LIVE-025 Safety Audit.md`, auditor Claude.
**Repository:** `dolphinesquidhunter-star/Squishums`
**Audit baseline:** `main` at `fa24677f70c934ede110be7f32b473618bdb5490`.
**Current main checked for this update:** `d852e1904bafbf303f6c3e5153c56badac11f49c`.
**Coordination branch:** `coordination/master-operating-record-20270101`; pre-update head `7bdd8d1827c85d5f4057e0cb4b63bcee5c882f8c`.
**Mode:** Read-only source/workflow inspection plus documentation-only coordination updates. No production code, live game, operational DB, credentials, or default-branch changes.
## 1. Executive decision
**LIVE PROGRESSION IS NOT AUTHORIZED.** COORD-003 says the audited main source does not implement a global latched stop, fail-closed survival state, confirmed escape handling, or global command budgets. Current main has advanced only by the CI schedule commit; the commit diff from `fa24677` to `d852e19` is the CI workflow update, not a LIVE-025 safety repair. The reported Hydrogen repair claims must not be treated as integrated until a precise candidate branch/PR and source/test evidence are produced and independently verified.
## 2. COORD-003 findings entered into the master register
### Confirmed defects on audited main (`fa24677`)
- **F1 Critical — spam warning is a 300-second timer, not a latched stop:** sending resumes after expiry; queues/tasks are not globally stopped or purged.
- **F2 Critical — failed flee/recall can fall through to attacks:** observed fake-transport sequence permitted `flee`, `recall`, then `kill orc`.
- **F3 Critical — escape success is assumed:** PANIC text and empty replies can be recorded as successful escape without room-change evidence.
- **F4 Critical — no enforced low/zero-HP emergency state:** `_incapacitated_paused` is written but not read; parsed death is the effective halt.
- **F5 Critical — no global command-rate or consecutive-command budget:** fingerprint changes bypass repeat count; different commands are unrestricted.
- **F6 Critical — queued command can dispatch after kill switch:** stop is checked before waiting for the send lock, not again immediately before wire write.
- **F7 High — nearly-dead foe exception overrides critical HP:** can continue attacking at 1 HP after a failed flee.
- **F8 High — unknown/zero max HP disables threshold:** missing or stale vitals can be interpreted as safe.
### Strongly supported defects / integration gaps
- **F9 Medium:** help lookups delay emergency escape.
- **F10 Medium:** spam-warning recognition requires an unbroken single line.
- **F11 High:** Mudlet reconnect hello can clear an engine stop.
- **F12 High:** orchestrator-only stop can leave brain sender open.
- **F13 High:** local cooldown refusal can be counted as a server-confirmed failed flee and arm unsafe logic.
- **F14 Medium:** stop during pre-send delay returns an empty response that may be treated as success.
- **F15 Medium:** pager Enter bypasses the unified gate and send-time stop checks.
### Unknowns preserved
The exact command that caused the incident spam warning and the exact command sequence before HP reached zero are not present in the incident log. Do not state them as known. Fake-transport reproductions demonstrate what code permits, not the exact live incident sequence.
## 3. Required repair and acceptance record
Record R1–R7 from COORD-003 as the required safety design:
1. One persistent, latched SafetyLatch at the lowest wire sender; recheck under the send lock immediately before write; every transport/pager/bridge path routes through it; warning halts, persists, cancels tasks, empties queues; only explicit operator reset clears it.
2. Enforced NORMAL / EMERGENCY / INCAPACITATED / HALTED state machine computed from each prompt before planning. EMERGENCY allow-list only bounded escape or proven heal; INCAPACITATED/HALTED permit no commands; unknown/stale vitals are not NORMAL; halt after bounded failed escapes.
3. Escape success requires fresh post-command prompt/room evidence proving room change and no combat, or explicit success plus fresh prompt. Silence, generic acknowledgement, and transport success are not proof.
4. Caller-independent wire budgets: proposed 1 command/sec, burst 3, 30/minute, maximum 10 identical consecutive lines; exceeding consecutive cap halts. Values remain proposals until owner approval.
5. Remove low-HP overrides; count only server-confirmed flee failures; no help lookups during emergency.
6. Persist last 200 outbound commands with time, source task, HP and reply; emit telemetry on halt.
7. Make live workflows manual-only and use one shared concurrency group before any live workflow can be enabled for testing.
COORD-003 regression matrix T1–T21 is the acceptance suite. Its eight release gates remain mandatory: F1–F8/F11/F12 fixed with baseline-failing tests; T1–T21 pass; static single-writer proof; incident replay halts without post-threshold attack; 10,000-step randomized fake-server test respects budgets/no writes after halt; live workflows manual-only/shared concurrency; independent reviewer reproduces; explicit director authorization for a short supervised live test.
## 4. Current GitHub baseline and workflow inspection
### Main
- Current main: `d852e1904bafbf303f6c3e5153c56badac11f49c`, parent `fa24677f70c934ede110be7f32b473618bdb5490`. The new commit is the scheduled CI cadence update; no LIVE-025 safety code change was found in that commit.
- Main's `.github/workflows` directory contains `ci-nightly.yml` and `capture-cartobot-map-screenshots.yml`; no live progression or live MUD workflow is present in that directory.
### CI workflow — active and executing
- Workflow ID `476486255`, state `active`, path `.github/workflows/ci-nightly.yml`.
- Triggers: pull requests, pushes to main and the CI branch, three-hour schedule, and manual dispatch.
- Jobs: Python unittest discovery; TypeScript tests, typecheck/lint and production build.
- Run `53175263509` on main SHA `d852e19`, schedule event: completed successfully. Both Python and TypeScript/build jobs completed successfully.
- Run `53172399724` on coordination PR head `7bdd8d1`: completed successfully. An earlier run on that branch failed and several were cancelled while commits were changing; the latest inspected PR-head run passed.
- Interpretation: offline CI is functioning. It does not prove live safety or gameplay.
### Map screenshot workflow — active, not gameplay
- Workflow ID `472503418`, state `active`.
- Push triggers are restricted to two named Cartobot archive branches; also supports manual dispatch.
- It captures rendered area-map panels. It is not a MUD command or progression workflow.
### Autonomous repair workflow — not executing its AI repair step
- PR #85 is open, not merged, on `automation/autonomous-repair-bootstrap`; its workflow file is not on main.
- The branch workflow includes a two-hour schedule, push trigger, Codex action, and permission to create a draft PR after a substantive change.
- Inspected runs `53115460379`, `53115502026`, and `53115625234` completed as GitHub jobs, but each skipped the Codex autonomous repair step (and downstream substantive-change/PR steps). No autonomous repair was performed by those runs. A green job result must not be described as an AI repair success.
### Claude PR #67 — live workflow hazard remains on its feature/base branch
- PR #67 remains open against `dawn-of-demise-world-knowledge`, not main. Its head is `007e1c92514691bce5c751ea3343832c6e0982a6`.
- Its `live-botbrain-progression.yml` supports manual dispatch and push-triggered live progression on `dawn-of-demise-world-knowledge`; its concurrency group is `squishums-single-live-game-session`.
- Its `live-mud-smoke.yml` supports manual dispatch and push-triggered live smoke tests on the same target branch; its concurrency group is `dod-live-mud-test-character`.
- The groups differ, so both workflows could contend for Testi if both are triggered. Their push triggers mean merging/changing relevant paths on that base branch can start live sessions. This matches COORD-003's workflow risk. Do not merge PR #67 into that branch in its current state.
- Run `53084326457` (manual live progression) failed in the progression step; run `53084884141` (live BotBrain telnet test) failed in its live test step. These are failures, not progression evidence.
## 5. Reprioritized project queue
**P0 — stop-ship:** (1) one latched wire-level stop and queue purge; (2) enforced survival states and unknown/stale HP fail-closed; (3) no attack fall-through and verified escape; (4) single writer plus caller-independent budgets; (5) Mudlet/orchestrator stop-latch reconciliation; (6) pager/send-delay integration; (7) live workflow containment and concurrency.
**P1 — prove safety:** baseline-failing tests for each defect; T1–T21; incident replay; randomized 10,000-step fake-server run; static single-writer audit; independent review.
**P2 — restore early progression blockers only after P0 acceptance:** healing reserve, room identity, truthful XP/quest attribution, training/practice guards, route/exit safety and recovery. Preserve existing finding IDs and PR ancestry; do not assume open PRs are integrated.
**P3+ — defer:** broad Cartobot parity, gear/economy expansion, advanced class progression, remort and Level 100 work until P0/P1 gates pass.
## 6. Claude's next assignment
**COORD-004 — Independent LIVE-025 repair-candidate and workflow safety verification.**
- Owner: Claude. Mode: read-only. Coordinator: ChatGPT. Director: user.
- Start from current main `d852e1904bafbf303f6c3e5153c56badac11f49c`; locate and pin the exact Hydrogen candidate branch/PR/commit containing the claimed LIVE-025 emergency repairs. Do not assume the fixes exist because they were reported.
- Compare candidate and main for F1–F8 and F11–F15. For each, report PRESENT / FIXED-IN-CANDIDATE / INTEGRATED-IN-MAIN / PARTIAL / NOT REPRODUCIBLE / BLOCKED, with exact path/function/line and diff evidence.
- Verify whether the candidate actually has a single wire writer, whether pager/bridge/telnet/keepalive/planner all route through it, whether stop is rechecked inside the lock immediately before write, and whether stop survives reconnect/restart/orchestrator start.
- Map T1–T21 to actual tests. Inspect test assertions and fixtures; identify absent tests, false-positive tests, and tests that do not fail on the audited baseline. Do not claim test execution unless logs/artifacts are present.
- Recheck current workflow triggers, workflow states, run history and concurrency groups on main and the candidate/base branch. Specifically determine whether any merge/push can start a live session and whether PR #67's two workflows can overlap.
- Reconcile Hydrogen's exact reported test counts/results against workflow artifacts and commit SHAs. Distinguish code-inspected, offline-tested, CI-verified and live-observed.
- Deliver a concise report with exact SHAs, source paths, findings, counterexamples, T1–T21 coverage, workflow risk, missing evidence and a go/no-go recommendation. If no candidate branch/PR can be located, return BLOCKED and state exactly what artifact is missing.
- Prohibitions: no code edits, no PR/branch/issue/workflow mutations, no live MUD commands, no DB mutation, no merge, no claim of independent review of Claude's own COORD-003 work.
## 7. Change-control note
This update records Claude's COORD-003 findings and the inspected GitHub workflow evidence. It does not accept a repair, authorize implementation, enable a live run, or merge any PR. Current main and coordination PR refs are pinned above. The task queue is updated separately with COORD-004.
