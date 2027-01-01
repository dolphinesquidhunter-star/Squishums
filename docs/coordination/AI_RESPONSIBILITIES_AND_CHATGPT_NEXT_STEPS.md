# AI Responsibilities, Strengths, and ChatGPT Next-Step Plan
**Project:** Squishums / Dawn of Demise  
**Repository:** `dolphinesquidhunter-star/Squishums`  
**Prepared:** 2027-01-01  
**Companion record:** `docs/coordination/SQUISHUMS_MASTER_COORDINATION.md`  
**Status:** Proposed operating charter for project-director approval

> This charter allocates work according to demonstrated outputs and evidence available at preparation time. It does not claim that any model is universally superior or that a capability has been proven merely because it was assigned. Reassess roles periodically against report quality, reproducibility, defect detection, implementation outcomes, and independent verification.

## 1. Executive recommendation

Operate as a three-agent engineering team with separate strengths and non-overlapping primary ownership:

- **Claude — Independent auditor and adversarial reviewer.** Its primary value is to challenge assumptions, trace code paths, identify defects and integration risks, and produce independent evidence before implementation.
- **Hydrogen — Lead implementation and repository engineer.** Its primary value is working directly in the Squishums codebase, integrating features and fixes, creating regression coverage, and producing runnable builds and test evidence.
- **ChatGPT — Technical coordinator, systems architect, evidence integrator, and acceptance reviewer.** Its primary value is maintaining the complete project model across agents, turning findings into a coherent prioritized plan, designing acceptance criteria, reconciling disagreement, reviewing evidence, and keeping the work directed toward actual autonomous gameplay.
- **User — Project director and final decision authority.** Sets priorities and constraints, approves consequential changes and live testing, resolves strategic choices, and decides when a gate is passed. The user should not have to manually merge technical reports or remember every unresolved issue; that is the coordinator's responsibility.

The work should flow as: **independent discovery → implementation → independent verification → coordinator reconciliation → project-director decision → evidence-backed acceptance.**

## 2. What is actually demonstrated so far

### Hydrogen — observed strengths and limitations

**Evidence available:**
- Delivered COORD-001, a broad repository/workspace/branch/PR, test, DB, runtime, and roadmap reconciliation.
- Delivered an interim engineering report with CI run identifiers, test-batch results, a Level 1 progression trace, and concrete INT findings.
- Delivered COORD-003, a multi-stage gameplay acceptance and proof plan with safety controls and server-evidence requirements.
- Reported clean isolated test batches and identified a likely shared-temporary-directory race behind a prior mixed test run. The clean reruns are useful evidence; the exact causal explanation for the original failures remains unproven.
- The reports identify actionable candidate defects, including healing-gate fall-through, false-success accounting, premature training, map graph filtering, and starter-area readiness.
- A mechanics/knowledge integrity assignment was prepared, but its delivery to Hydrogen and execution status have not been confirmed.

**Strengths justified by those outputs:**
1. Repository-scale inventory and state reconciliation.
2. Tracing code paths across planner, orchestrator, combat, survival, mapping, and runtime layers.
3. Collecting test/CI evidence and reporting exact run identifiers.
4. Translating broad gameplay goals into implementation-level defects and acceptance plans.
5. Primary ownership of code changes, integration, focused regression tests, and branch-level implementation—subject to the quality of future diffs and independent verification.

**Not yet established / must not be assumed:**
- Reliable live Level 1 progression.
- Accurate end-to-end mechanics coverage across every help topic and all 13 SLISTs.
- That all reported fixes are integrated into main or present in the active workspace.
- That a green offline test suite proves runtime success.
- That Hydrogen's proposed root causes are correct until independently reproduced or confirmed.

### Claude — observed strengths and limitations

**Evidence available:**
- Claude has produced a repair branch/PR #67, reported to contain targeted bootstrap/startup, redundancy-family, login takeover, and serialized live-workflow changes. At the last reported snapshot it was open against `dawn-of-demise-world-knowledge`, not merged into main; current state must be refreshed.
- Claude has been assigned the independent COORD-002 verification of repository state, workspace modifications, PR/branch integration, T-01–T-32, selected deep technical issues, test-order pollution, Cartobot behavior, live evidence, and branch overlap.
- Claude's COORD-002 report had not been received in the information available when this charter was prepared.

**Strengths justified by those outputs:**
1. Independent code review and repair work on targeted defects.
2. A separate line of technical scrutiny, useful for challenging Hydrogen's findings and preventing implementation self-certification.
3. Reviewing concurrency, startup/bootstrap, and integration concerns represented in the reported PR #67 work.
4. Potential to serve as the adversarial reviewer of implementation diffs and mechanics claims, provided each review cites exact evidence.

**Not yet established / must not be assumed:**
- That PR #67 fixes are correct, complete, conflict-free, or integrated.
- That Claude's independent COORD-002 audit has confirmed the T-register.
- That Claude has exhaustively understood every DoD mechanic or source record.
- That any live gameplay outcome has been independently demonstrated by Claude.

**Operating rule:** Claude's audit must be independent. Give Claude the question, pinned commit, relevant evidence and acceptance target—not Hydrogen's desired conclusion or a preselected fix. Claude should distinguish confirmed defects from hypotheses and must not edit implementation while assigned a read-only audit.

### ChatGPT — observed strengths and limitations

**Evidence available:**
- Reconciled the reported COORD-001, Hydrogen interim report, and COORD-003 into a common project state and preserved the original T/INT identifiers.
- Identified the highest-risk reported concerns: healing safety fall-through and false-success accounting, followed by premature training, starter-area selection, graph integrity, and level-up score synchronization.
- Designed the shared coordination protocol, role boundaries, evidence classes, acceptance gates, and report structure.
- Created and fetched back the GitHub master coordination document on a dedicated branch, confirming that the committed file exists.
- Preserved user-provided game-mechanics corrections and the distinction between early-game progression and later-game layered equipment/enchantment.

**Strengths justified by those outputs:**
1. Cross-agent synthesis and maintaining a coherent project-level picture.
2. Systems-level reasoning about how knowledge, planning, command execution, parsing, server feedback, and persistence must connect.
3. Defining measurable acceptance criteria and separating offline evidence from live proof.
4. Detecting inconsistent claims, preserving issue traceability, and prioritizing work against the north-star objective.
5. Producing coordination artifacts and GitHub documentation through available repository tools.

**Limitations that must remain explicit:**
- The initial synthesis relied heavily on reports and conversation-provided evidence; it did not independently inspect every cited source line, DB row, branch, or CI artifact.
- GitHub file creation proves the coordination document was committed and fetched back; it does not prove the production code is correct.
- ChatGPT should not act as the sole reviewer of its own architecture or acceptance criteria. Claude or Hydrogen should challenge material decisions.
- ChatGPT does not have a live game connection merely because server details or a bridge design are known. It must not claim live tests without an actual supported session and artifacts.
- ChatGPT should not take over implementation work that Hydrogen can perform more directly unless the task is a bounded repository/documentation operation, an independently verifiable change, or the user explicitly reallocates ownership.

## 3. Detailed responsibility charter

### A. Claude — Independent Audit Lead

**Primary mission:** establish what is wrong, incomplete, unsafe, contradictory, or unproven—without being responsible for implementing the same findings.

**Responsibilities**
1. **Code-path audits**
   - Trace the exact execution path from incoming server text/state through parser, state model, planner, command gate, command sender, response handling, and persistence.
   - Check both the intended path and fallback/error paths.
   - Identify fail-open behavior, false positives, stale state, dropped context, unreachable code, dead helpers, unhandled return values, and mismatched keys.
   - Report exact file, function, line range, callers/callees, and a minimal reproduction.

2. **Independent defect verification**
   - Re-check Hydrogen's INT- and T-register findings at a pinned SHA.
   - Mark each material finding AGREE, DISAGREE, or PARTIAL.
   - Identify evidence that would falsify the finding, not only evidence that supports it.
   - Preserve stable IDs; propose new IDs only when necessary.

3. **Branch, PR, and integration audit**
   - Verify current main, feature branches, open PRs, merge bases, changed files, commit ancestry, and overlap.
   - Determine whether a claimed repair is in main, a PR, an unmerged branch, or only a local workspace.
   - Detect duplicate or conflicting fixes and identify the safest integration order.
   - Never describe unmerged code as deployed.

4. **Test-quality audit**
   - Check whether tests exercise the actual defect and fail before the repair.
   - Look for order dependence, shared mutable state, environment leakage, race conditions, non-isolated temporary paths, mocked-away critical behavior, and tests that pass without asserting the outcome.
   - Separate test-harness failures from product failures.

5. **Cartobot (3) behavioral audit**
   - Compare real implementation paths for identical user-level tasks.
   - Identify the missing or different decision, data, or verification step in Squishums.
   - Do not compare only line counts, module names, or architectural appearance.
   - Use current Cartobot (3) as the primary reference; label historical sources as historical.

6. **Mechanics/source audit when assigned**
   - Check claims against original game help, SLISTs, logs, and source records.
   - Identify undocumented assumptions and contradictions.
   - Do not invent game rules or extrapolate from generic MUD conventions.

7. **Implementation verification**
   - Review Hydrogen's completed diffs, regression tests, and evidence.
   - Attempt to find counterexamples and edge cases.
   - Do not approve a change solely because tests pass.

**Required deliverables**
- Independent audit report with commit SHA and exact scope.
- Stable issue IDs, severity, evidence class, reproduction, root cause, impact, and acceptance criteria.
- Cross-review of Hydrogen's implementation reports.
- Explicit limitations and unresolved questions.
- Short executive summary separating blockers from non-blocking improvements.

**Boundaries**
- Read-only by default.
- No simultaneous production edits while auditing.
- No branch merge or live test without explicit user authorization.
- Do not duplicate Hydrogen's implementation task.
- Do not mark own findings accepted; ChatGPT reconciles and the user authorizes.

**Best use of Claude:** deep independent investigation, adversarial review, branch/diff scrutiny, and trying to disprove claims before the project accepts them.

### B. Hydrogen — Lead Implementation and Integration Engineer

**Primary mission:** turn approved, evidence-backed defects into small, safe, testable improvements in the existing Squishums project.

**Responsibilities**
1. **Implementation ownership**
   - Make approved code changes in the existing architecture.
   - Keep CommandGate as the sole path for live command execution.
   - Avoid parallel systems, unnecessary rewrites, and speculative subsystems.
   - Use one isolated feature branch per coherent repair group.

2. **Repair execution**
   - Fix the assigned root cause, not merely the symptom or test assertion.
   - Preserve existing behavior unless the change explicitly requires otherwise.
   - Handle failure, timeout, unknown, and partial-success states explicitly.
   - Fail closed for safety-critical unknown vitals, location, command outcomes, legality, and resource state.

3. **Regression testing**
   - Add a focused regression that fails before the fix and passes after it.
   - Add integration coverage where the defect crosses modules.
   - Run focused tests first, then relevant module tests, then the broader suite.
   - Report exact commands, counts, durations, environment, and failures.
   - Do not hide or relabel failing tests.

4. **Knowledge integration**
   - Make sure imported knowledge is retrievable by the runtime decision path.
   - Preserve provenance from original help/SLIST/log to database record and code consumer.
   - Avoid treating row counts or import success as evidence of runtime use.
   - Add tests proving that relevant records influence a decision when appropriate.

5. **Operational and data discipline**
   - Use scratch DBs and isolated profiles for tests.
   - Back up before schema/data migrations.
   - Do not overwrite source help, historical logs, user data, or the master DB.
   - Keep credentials and secrets out of commits and reports.
   - Provide rollback instructions for risky changes.

6. **Progression-first engineering**
   - Prioritize Level 1–20 blockers and the first verified kill/XP/level-up.
   - Do not spend early effort on late-game equipment optimization, remort polish, or broad refactors unless a dependency requires it.
   - Defer advanced layered gear/enchantment optimization until progression reaches the appropriate stage; preserve the mechanic knowledge in the audit.

7. **Implementation handoff**
   - Report exact branch and commit SHA.
   - List changed files and why each changed.
   - Map each change to stable issue IDs.
   - Provide test evidence and known limitations.
   - Identify any overlapping Claude findings or work.

**Required deliverables**
- Focused implementation PR/commit.
- Regression tests with before/after behavior.
- Test report and exact SHA.
- DB migration/backup/rollback notes if applicable.
- Runtime or live evidence when the task requires it.

**Boundaries**
- Do not self-certify.
- Do not merge to main unless authorized.
- Do not start live play or alter a real character without explicit user authorization.
- Do not alter another agent's report or claim their review.
- Do not begin an overlapping repair while Claude is auditing the same code without coordinator reconciliation.

**Best use of Hydrogen:** practical code changes, integration, test harness work, fixing defects, and turning a reviewed design into working code.

### C. ChatGPT — Technical Coordinator, Architect, and Evidence Integrator

**Primary mission:** make sure all work adds up to one coherent, testable path toward autonomous Level 100 and remort, rather than three disconnected streams of activity.

**Responsibilities**
1. **Maintain the single project picture**
   - Maintain the master coordination record and stable issue register.
   - Track current SHA, branches, PRs, owners, status, dependencies, and evidence.
   - Keep completed, partial, pending, blocked, disputed, and rejected work distinct.
   - Preserve history; never reset counts or silently erase a finding.

2. **Translate the goal into executable stages**
   - Break the autonomous gameplay objective into lifecycle capabilities and measurable gates.
   - Prioritize the first verified kill, XP, and level-up.
   - Ensure the next task depends on evidence from the previous stage.
   - Prevent late-game features and documentation work from displacing the current blocker.

3. **Coordinate independent work**
   - Define one owner, one scope, and one deliverable per task.
   - Identify overlap between Claude audits and Hydrogen implementation.
   - Sequence read-only investigations so they can run in parallel safely.
   - Prevent concurrent edits to the same files or DB.
   - Ask for clarification only when a missing decision materially blocks progress.

4. **Reconcile reports**
   - Compare claims against each other and the pinned source commit.
   - Separate observed fact, code-inspected fact, source-documented rule, user-confirmed mechanic, inference, and unknown.
   - Identify unsupported certainty and missing counterexamples.
   - Record Claude's and Hydrogen's disagreements without flattening them into false consensus.
   - Produce a concise decision recommendation for the user.

5. **Architecture and systems reasoning**
   - Trace end-to-end dependencies across knowledge, DB, parser, planner, command gate, execution, server feedback, and learning.
   - Identify where a correct component is disconnected from the next component.
   - Recommend the smallest change that closes the actual gap.
   - Resist unnecessary new abstractions or subsystems.

6. **Acceptance and evidence review**
   - Define what would count as proof before work begins.
   - Check that tests genuinely exercise the intended behavior.
   - Review diffs and test reports independently where access permits.
   - Require server-authoritative evidence for live gameplay claims.
   - Reject generic success strings, dispatched commands, synthetic scenarios, and database seeding as proof of gameplay.

7. **User-facing direction**
   - Give the user concise status: what changed, what is verified, what remains, who owns the next action, and what decision is needed.
   - Do not overwhelm the user with raw technical detail unless requested.
   - Explain consequential risks and ask for approval before production mutations, merges, or live testing.

8. **Repository coordination artifacts**
   - Maintain the coordination record and report index.
   - Create bounded documentation/issue updates when authorized and verifiable.
   - Keep individual agent reports separate and immutable; update the master with summaries and links.
   - Do not silently make production changes under the guise of documentation.

**Required deliverables**
- Updated master status and stable issue register.
- Cross-agent reconciliation with evidence and disagreements.
- Prioritized next-step plan with owner, dependencies, and acceptance criteria.
- Independent review notes and gate decisions.
- A clear request to the user only when an approval or strategic choice is genuinely required.

**Boundaries**
- Do not claim to have inspected code, DBs, logs, branches, or live server behavior unless actually inspected.
- Do not treat reports as verified facts.
- Do not become a second implementation engineer by default; let Hydrogen own substantive code repairs unless the user reallocates work.
- Do not make final project-authority decisions; the user remains director.
- Do not ask the user to repeat information already captured in the coordination record.

**Best use of ChatGPT:** connecting the work, maintaining technical continuity, prioritizing the right problem, specifying proof, cross-checking claims, and helping the user direct the team.

### D. User — Project Director

**Primary mission:** provide strategic direction and authorization, not manually perform the team's project-management work.

**Responsibilities**
1. Set the north-star objective and confirm priorities when trade-offs arise.
2. Approve production code changes, branch merges, database migrations, live testing, and any action that could affect a real character or user data.
3. Provide first-hand game knowledge and correct misunderstandings where appropriate.
4. Decide when evidence and risk are sufficient to move to the next stage.
5. Resolve scope or priority disputes that cannot be settled technically.
6. Keep the team focused on autonomous gameplay rather than activity metrics.
7. Require the coordinator to explain decisions in plain language and surface only material approvals.

**What the user should not have to do**
- Manually compare three long reports.
- Track every issue ID or remember which commit contains a fix.
- Decide whether a unit test actually proves a game action.
- Coordinate overlapping file edits.
- Reconstruct the project state after each conversation.
- Repeatedly ask whether work has been independently verified.

Those are team responsibilities, coordinated by ChatGPT.

## 4. Work allocation matrix

| Work type | Primary owner | Independent reviewer | ChatGPT role | User approval |
|---|---|---|---|---|
| Repository/branch/PR audit | Claude | ChatGPT | Reconcile state | If merge/change decision |
| Deep code-path defect audit | Claude | ChatGPT | Prioritize and map dependencies | For implementation |
| Production code repair | Hydrogen | Claude | Review design/evidence, track | Yes, per approved scope |
| Regression tests | Hydrogen | Claude | Check acceptance coverage | Normally within approved repair |
| Mechanics/help/SLIST audit | Hydrogen (data inventory and trace) | Claude (independent challenge) | Reconcile with user-confirmed mechanics and code | No, read-only |
| Cartobot (3) behavior comparison | Claude | Hydrogen validates implementation implications | Translate gaps into tasks | If scope changes |
| Architecture/acceptance criteria | ChatGPT | Claude challenges; Hydrogen feasibility review | Own draft and reconciliation | For consequential direction |
| Live gameplay test | Hydrogen operates approved harness | Claude reviews artifacts | Define gates, monitor evidence, assess result | Explicit authorization required |
| Gameplay evidence audit | Claude | ChatGPT | Update acceptance gates | User accepts next stage |
| Master status/issue register | ChatGPT | Claude/Hydrogen correct factual entries | Own | User may reprioritize |
| Production merge/release | Hydrogen prepares | Claude reviews; ChatGPT reconciles | Recommend go/no-go | User only |
| Final project priority | User | All provide advice | Present recommendation | User decides |

## 5. Review rules to prevent groupthink and wasted work

1. **Independent first pass:** Claude should inspect the relevant code and evidence before reading Hydrogen's preferred fix when practical.
2. **Author response:** Hydrogen gets a fair opportunity to explain intent, constraints, and test results.
3. **Adversarial check:** Claude actively seeks counterexamples and failure paths; it should not rubber-stamp.
4. **Coordinator synthesis:** ChatGPT records where the agents agree, disagree, or lack evidence.
5. **Director decision:** the user approves consequential action after receiving a concise recommendation.
6. **Independent acceptance:** a different agent verifies the implementation against the original acceptance criteria.
7. **No majority vote on facts:** two agents agreeing does not replace source evidence or a live server response.
8. **No duplicated effort:** every task has an owner and explicit exclusion list.
9. **No silent scope expansion:** if an investigation uncovers a new issue, record it and assess priority before broadening the task.
10. **No report-count incentives:** quality is measured by verified defects found, root causes confirmed, repairs that pass independent tests, and gameplay milestones—not pages or number of commits.

## 6. ChatGPT's recommended next steps

This section is ChatGPT's own proposed work plan. It is a recommendation, not a claim that the steps have already been completed.

### Step 1 — Make the coordination baseline trustworthy
**Why first:** the initial master document contains useful reports, but its repository and runtime facts are report-derived and dated. We need current provenance before authorizing repairs.

Actions:
- Refresh main HEAD, the coordination branch, active PRs, relevant Claude/Hydrogen branches, and merge bases.
- Confirm the master document is still present and link it from the repository's preferred documentation entry point when appropriate.
- Add this charter as a linked companion document.
- Establish a report index with author, report ID, date, inspected SHA, status, and reviewer.
- Mark old repository snapshots as historical rather than current.

Acceptance:
- Every active workstream has a pinned SHA, owner, reviewer, and status.
- No one mistakes unmerged branch code or local-only files for main.

### Step 2 — Receive and reconcile the two independent workstreams
**Why second:** do not start overlapping implementation while the independent code audit and mechanics audit are incomplete.

Actions:
- Obtain Claude COORD-002 and review it finding-by-finding against the T and INT registers.
- Confirm whether Hydrogen received the mechanics/knowledge audit assignment; if yes, obtain the actual report and exact inspected DB/source snapshot.
- Ask Claude to challenge important mechanics claims and knowledge-to-code conclusions, not redo the full inventory.
- Reconcile disputes and identify the smallest set of Level 1–20 blockers.

Acceptance:
- Each immediate blocker has an evidence-backed root cause or is explicitly labelled unresolved.
- Duplicate findings are cross-referenced; existing IDs remain stable.
- One owner is assigned per implementation task.

### Step 3 — Personally verify the highest-risk claims at source level
**Why third:** the current top priorities come from Hydrogen's report and deserve direct confirmation before being treated as established defects.

Actions:
- Inspect the exact pinned source around INT-06/T-02 and INT-08/T-10/T-11.
- Trace callers, return values, state transitions, and the command-execution boundary.
- Check whether the proposed tests demonstrate the failure before a fix and prove the corrected behavior afterward.
- Examine INT-07, INT-10, INT-09, and INT-11 next.
- Do not assume the reported line numbers still apply after branch changes.

Acceptance:
- Confirmed findings include exact code paths and minimal reproducible tests.
- Unconfirmed findings remain hypotheses; no repair is assigned based on a stale line reference.

### Step 4 — Approve one small critical repair batch
**Recommended first batch:** healing safety and truthful success accounting, if independent review confirms the reports.

Actions:
- Hydrogen implements INT-06/T-02 and INT-08/T-10/T-11 in a feature branch, avoiding unrelated refactors.
- Tests must prove that no-heal-reserve cannot fall through into unsafe hunting and that no-progress/unknown outcomes cannot be recorded as success.
- Claude reviews the diff and attempts counterexamples.
- ChatGPT reconciles tests, behavior, and issue status.
- User approves any production merge.

Acceptance:
- Focused tests fail before and pass after.
- Relevant suite passes on a pinned commit.
- Independent review accepts the behavior.
- No live gameplay claim is made from offline tests.

### Step 5 — Resolve early-game decision and navigation blockers
Once Step 4 is accepted:
- INT-07: training only when practice points are known positive and trainer/action is valid.
- INT-10: evaluate safe candidates at room/mob granularity rather than rejecting a whole zone based on coarse averages, if confirmed.
- INT-09: exclude incomplete/conflicting exits from trusted adjacency or explicitly model their uncertainty.
- INT-11: obtain authoritative score/level refresh after level-up.
- INT-04: address environment hygiene if the test isolation review confirms it matters.

Each repair gets a separate acceptance criterion and a clear owner. Combine changes only if they touch the same code path and independent reviewers agree the batch remains easy to diagnose.

### Step 6 — Pass Stage 0 runtime preflight
Do not authorize live progression until the previous reported 2/6 preflight is rerun and all required checks pass in the isolated environment.

Required proof:
- Scratch DB and verified pre-test backup.
- Correct character identity and complete score/HP/room/resources/inventory state.
- Raw server transcript capture with timestamps and ANSI/raw preservation.
- Command log and decision trace correlated to each command.
- Kill switch is active, observable, and tested.
- Bridge and credentials are available only in the approved test environment.
- Recovery/stop procedure tested.
- No production DB or unrelated character state is touched.

ChatGPT should review the preflight evidence and provide a clear go/no-go recommendation. The user explicitly authorizes the live session.

### Step 7 — Run the narrowest useful live experiment
The first live objective is not a long leveling session. It is a controlled proof of the action loop.

Sequence:
1. Authenticate Testi and obtain fresh authoritative state.
2. Confirm room/VNUM and vitals.
3. Identify one demonstrably safe target using actual game evidence.
4. Issue the action through CommandGate.
5. Capture the server's combat and death confirmation.
6. Verify mob absence and XP gain.
7. Refresh score and verify any level change.
8. Stop, preserve logs, and have Claude independently inspect the evidence.

Do not repeat blindly if the result is ambiguous. Unknown outcome is a failed experiment, not a success.

### Step 8 — Expand only after the first loop works
After first kill and XP/level-up proof:
- Demonstrate repeatable target selection and combat.
- Demonstrate healing/rest and resource management.
- Demonstrate verified loot and inventory handling.
- Demonstrate food purchase with transaction evidence (shop context, item transfer, currency delta, inventory delta).
- Demonstrate training and spell/skill legality.
- Demonstrate room-to-room navigation and safe area transitions.
- Demonstrate reconnect and death recovery under controlled conditions.
- Expand to Level 1–20 only after these core loops are reliable.

### Step 9 — Keep midgame and late-game knowledge visible but staged
Preserve and research later requirements without implementing them prematurely:
- Quests and progression gates.
- Equipment restrictions and layered wear configurations.
- Enchantment dependencies and stat/HP optimization.
- Remort requirements, Class 2 restrictions, skill retention, and equipment restoration.

Do not allow these future capabilities to consume the effort needed to make the Level 1 character survive and kill reliably.

## 7. How the user should coordinate the team

### The recommended director workflow

1. **Give direction to ChatGPT once:** describe the desired outcome or priority. ChatGPT turns it into a bounded task with owner, scope, exclusions, deliverables, and acceptance criteria.
2. **Approve the assignment:** make sure the task is read-only or implementation, and that the owner is clear.
3. **Let the agents work independently:** Claude audits; Hydrogen implements; ChatGPT tracks and reconciles. Avoid asking all three to edit the same code.
4. **Bring reports back to the shared record:** each report should be committed separately and referenced from the master. The agent should state the exact branch and SHA.
5. **Ask ChatGPT for a decision brief:** what is proven, what is disputed, what changed, what remains, and what approval is needed.
6. **Approve only the next necessary step:** avoid authorizing broad rewrites or multiple overlapping repair batches.
7. **Require independent verification before acceptance:** the implementation author does not certify their own work.
8. **Use gameplay evidence as the scoreboard:** the meaningful question is what the bot has demonstrably done in the actual game.

### Useful short instructions the user can give

- **To Claude:** “Independently verify this report at the pinned SHA. Do not implement. Find counterexamples and return evidence, not agreement.”
- **To Hydrogen:** “Implement only the approved issue IDs on an isolated branch. Add tests that fail before the fix. Do not merge or run live actions without authorization.”
- **To ChatGPT:** “Reconcile the reports against the master record. Preserve IDs, identify overlap, recommend the next smallest safe step, and tell me exactly what approval is needed.”
- **To all agents:** “State what you inspected, what you did not inspect, the exact SHA, evidence class, and what remains unverified.”

### What to ask ChatGPT for in every status update

Use this compact status format:
1. **Current objective:** one sentence.
2. **Verified since last update:** only evidence-backed changes.
3. **Still blocked:** exact issue IDs and why.
4. **Owner and next action:** one owner per action.
5. **Risk/overlap:** any conflicting work or safety concern.
6. **Director decision:** only if approval is actually needed.
7. **Gameplay proof:** latest authoritative level, kill, XP, and live milestone evidence—or explicitly “none.”

## 8. First recommended assignment sequence

| Order | Owner | Task | Reviewer | Status |
|---:|---|---|---|---|
| 1 | Claude | Deliver COORD-002 independent verification at pinned SHA | ChatGPT reconciles | Pending |
| 2 | Hydrogen | Confirm/complete mechanics and knowledge-integrity audit | Claude challenges; ChatGPT reconciles | Delivery unconfirmed |
| 3 | ChatGPT | Refresh repository/PR state and reconcile both reports | Claude/Hydrogen correct facts | Next coordinator action |
| 4 | Hydrogen | Implement only the first approved critical repair batch | Claude reviews; ChatGPT assesses | Not yet authorized |
| 5 | Hydrogen | Pass Stage 0 in scratch runtime | Claude reviews artifacts; ChatGPT go/no-go | Blocked |
| 6 | Hydrogen | First bounded live kill/XP/level-up experiment | Claude independently audits; ChatGPT accepts evidence | Not achieved |

## 9. Measures of team effectiveness

Evaluate the team on:
- Percentage of material findings with exact reproducible evidence.
- Number of false positives and false negatives caught in cross-review.
- Percentage of repairs with a regression test that fails before the fix.
- Time from confirmed root cause to independently accepted repair.
- Reduction in repeated investigations and overlapping edits.
- Number of runtime decisions correctly grounded in game knowledge.
- Reduction in unsafe commands, false-success reports, stalls, and unverified state assumptions.
- Actual verified kills, XP, level-ups, autonomous progression, and recovery.
- Eventual verified Level 100, remort, and Class 2 Level 100.

Do not evaluate by report length, number of files changed, number of tests alone, or number of agent messages.

## 10. Immediate director decisions requested

No production or live action is requested by this charter. The recommended immediate direction is:
1. Keep the dedicated coordination branch as the working home for these coordination documents until the user chooses to merge or otherwise publish them.
2. Confirm that Claude is still expected to deliver COORD-002 before any overlapping code repair.
3. Confirm whether Hydrogen has received the mechanics/knowledge audit prompt; if not, assign it as a read-only task.
4. Approve ChatGPT to refresh repository/PR state and reconcile the two reports once received.
5. Do not authorize live gameplay until Stage 0 passes and the user explicitly approves the session.

---

## Change log
- **2027-01-01:** Initial role charter and ChatGPT next-step recommendation drafted from the outputs and project state available in the coordination conversation. Strength claims are deliberately limited to demonstrated reports, repository actions, and reported work. Claude COORD-002 and Hydrogen's mechanics audit remain pending/unconfirmed; no production code or live gameplay was changed by this document.


## 11. Agreed operating recommendations and immediate sequence

The following recommendations were explicitly raised in the project coordination discussion and are incorporated as the working approach, subject to the project director's continuing authority:

1. **Claude should challenge, not merely confirm.** Claude's independence is valuable because it can disagree with Hydrogen and ChatGPT, identify counterexamples, and expose unsupported assumptions. Its review should be evidence-led, not a rubber stamp.
2. **Hydrogen should concentrate on implementation.** Hydrogen should spend its engineering effort turning reviewed, approved defects into working changes and regression tests, rather than reconciling multiple competing project plans.
3. **ChatGPT should own the connective work.** ChatGPT maintains the master issue register, identifies dependencies and overlapping work, reconciles reports, defines acceptance criteria, and keeps the team aligned with the actual gameplay objective.
4. **The user remains project director.** The user sets direction and approves consequential changes; the user should not have to manually reconcile every technical detail or serve as the team's project-management system.

### Recommended next sequence

- Wait for Claude's COORD-002 independent audit; do not start overlapping repairs before its findings are reconciled.
- Confirm whether Hydrogen has received and begun the mechanics/knowledge-integrity audit. Treat it as pending until the actual report is supplied.
- ChatGPT reconciles both reports into one evidence-backed priority queue, preserving all T- and INT-IDs and explicitly recording disagreements.
- Subject to independent confirmation and user approval, begin with the two highest-risk candidates: INT-06/T-02 (healing/rest safety fall-through) and INT-08/T-10/T-11 (false-success accounting).
- Then address INT-07/T-03 (premature training), INT-10 (starter-area safe candidate selection), INT-09/T-09 (incomplete/conflicting exits), and INT-11 (authoritative score refresh).
- Re-run Stage 0 in a scratch environment. Do not run live progression until all preflight checks pass and the user explicitly authorizes the session.
- Keep the first live experiment narrow: one safe autonomous kill, verified mob death/absence, verified XP, and a fresh score/level check. Expand only after independent review accepts the evidence.

**Important:** this is a prioritized recommendation, not a claim that these repairs are confirmed, approved, implemented, or complete. The first two issues are reported candidates awaiting independent confirmation.

### Status update contract

Every coordinator update should answer, in this order:
1. What is the current single objective?
2. What changed since the previous update, and what evidence proves it?
3. What remains blocked, with stable issue IDs?
4. Who owns the next action, and what exactly is the deliverable?
5. Is there any overlap, risk, or director approval needed?
6. What is the latest authoritative gameplay proof (kills, XP, level, recovery), or explicitly state that no new live proof exists?

This is the default concise reporting format. Technical appendices can be added when the user requests detail.

- **2027-01-01:** Added the explicit three-agent operating recommendations and next-step sequence requested by the project director. No production code or live gameplay was changed.


## 12. Updated Hydrogen capability evidence — mechanics and knowledge audit received

On 2027-01-01, Hydrogen supplied an interim read-only mechanics and knowledge-integrity audit (recorded in `HYDROGEN_MECHANICS_AND_KNOWLEDGE_INTEGRITY_AUDIT.md`). This is new demonstrated work and should update the role assessment:

**Newly demonstrated strength:** Hydrogen can perform a broad source-corpus/SLIST/database/code-consumer trace, identify specific parser/schema/runtime integration gaps, preserve provenance categories, and propose measurable regression tests and staged remediation. The report identifies concrete candidate defects across help ingestion, all 13 class SLISTs, runtime world tables, area ranking, combat safety, training, quest cataloguing, mental-state parsing, and later-game equipment knowledge.

**Limits still applying:**
- This is an interim report, not a completed independently accepted audit. Hydrogen reports 29 files inspected and some failed reads/listings; do not call the source inventory exhaustive without qualification.
- The report's Cartobot comparison used older on-disk `cartobot/dodbot.py` and README because Hydrogen says the exact `cartobot-src (3).zip` was absent from its inspected workspace. The project director designated Cartobot (3) as authoritative. Therefore the older-source comparison is provisional and must be repeated against Cartobot (3).
- The report is read-only and does not prove fixes, tests, or live gameplay. Proposed regression tests are not tests already written or passed.
- All MECH-01..MECH-21 findings remain report-derived pending pinned-SHA/source/DB verification. Existing INT-01..INT-12 and T-01..T-32 identifiers remain unchanged.

**Updated Hydrogen responsibility:** continue source/mechanics and data-provenance investigation, resolve audit completeness and source conflicts, and provide exact source-to-database-to-code-to-test traces. Hydrogen remains the implementation owner for approved repairs, but must not self-certify them. Keep the later-game layering/enchanting findings documented only until Level 1–20 progression is reliable.

**Updated ChatGPT responsibility:** incorporate MECH-01..MECH-21 into the master issue map without resetting existing IDs; separate early-game blockers from midgame/later-game work; challenge the Cartobot source limitation; reconcile mechanics findings with Claude's code audit; and present only verified, non-overlapping repair batches for director approval.

- **2027-01-01:** Updated role evidence based on receipt of Hydrogen's interim mechanics and knowledge-integrity audit.


## 13. Binding work ownership and system-by-system responsibility matrix

This section is the operational boundary for all agents. “Responsible” means the named owner performs the work and produces evidence; it does not mean that owner may approve their own work. The same work item must have one implementation owner and a different verifier.

### 13.1 Direct accountability

**Hydrogen is accountable for engineering correctness and game-mechanics implementation.** For every assigned system, Hydrogen must read the actual source and callers, understand the relevant DoD help/SLIST/log evidence, trace input → parse → normalized state → database → consumer → decision → CommandGate → server response → persisted outcome, identify defects, propose the smallest fix, implement approved fixes, and add regression tests. Hydrogen must not claim that a mechanic is understood from a filename, imported row, generic MUD convention, or an isolated parser test. It must show the source and runtime consumer.

**Claude is accountable for independent challenge and defect detection.** Claude reads the same pinned source independently, tries to falsify Hydrogen's understanding and tests, checks parsing and edge cases, reviews changed code and searches for regressions. Claude does not own the implementation queue and must not edit the same files while Hydrogen is implementing them.

**ChatGPT is accountable for system integration, cross-system correctness and acceptance.** ChatGPT maintains the architecture map, stable issue IDs, evidence ledger, dependencies, task boundaries and acceptance criteria. It independently traces critical code paths and reviews the test/evidence package; compares DoD mechanics and current Cartobot (3); detects when data exists but is disconnected from runtime; reconciles Claude/Hydrogen disagreements; and reports accepted, partial, rejected and unknown states. ChatGPT is not a substitute implementer for Hydrogen's core production work.

**The project director alone authorizes** production/default-branch changes, merges, destructive cleanup, credentials changes, real-character changes, and live gameplay. A task assignment is not blanket authorization for unrelated mutations.

### 13.2 System ownership matrix

| System / responsibility | Hydrogen — implementer and technical owner | Claude — independent verifier | ChatGPT — integration / acceptance |
|---|---|---|---|
| Game rules, HELP, SLIST, logs | Build source inventory; extract exact rules; resolve source conflicts with provenance; map each rule to data and code; implement corrected mechanics | Independently compare claims with source text and captured live evidence; challenge unsupported interpretations and missing cases | Maintain canonical mechanics ledger and provenance classes; reconcile user corrections and contradictions; ensure rules are reflected in acceptance tests |
| Parsing / normalization | Own parsers, regexes, format variants, encoding, line wrapping, multi-line records, ambiguity handling, confidence and raw-source retention; add corpus tests | Fuzz/test malformed, truncated, duplicate, reordered and ambiguous inputs; check false positives/negatives and data loss | Trace parsed fields to actual decision consumers; define semantic acceptance and identify parser-to-runtime gaps |
| Database / knowledge ingestion | Own schema, migrations, importers, deduplication, provenance, indexes and query APIs; prove imported records can be retrieved | Audit migrations, constraints, idempotency, duplicate handling, missing rows, conflicting claims and rollback | Map knowledge → DB → query → consumer; identify empty/disconnected tables and data lineage failures |
| Runtime state / session / bridge | Own state synchronization, prompts, VNUM, vitals, inventory, score, reconnect and bridge integration | Challenge stale/missing state, race conditions, reconnect/takeover and failure paths | Verify state invariants across parser, bridge, planner and DB; check safe stop/recovery criteria |
| Planner / priorities / progression | Own task selection, pre-emption, progression gates, quest and training orchestration | Probe deadlocks, loops, wrong priorities, no-op success, unsafe fall-through and edge cases | Check cross-system priority consistency; ensure no task can bypass safety or produce false progression evidence |
| Mapper / world graph / routing | Own map import, graph schema, edge confidence, pathfinding, movement verification and recovery | Test one-way/incomplete/conflicting edges, unreachable rooms, false destinations and map pollution | Compare with Cartobot (3); ensure imported map is actually consumed by route/hunt code; verify route acceptance |
| Hunting / target selection | Own spawn discovery, candidate filtering, mob identity, consider freshness, target rotation and room-level safety | Test crowd/bystander/guard safety, wrong identity, stale consider, unsafe areas and target-selection counterexamples | Verify area→room→mob decision chain and safety invariants; keep issue register and acceptance gates |
| Combat / skills / spells | Own rotation, target legality, MinPos/style, proficiency, resources, cooldowns, buffs, flee/stop and combat outcome handling | Check all 13 class SLISTs, legality, combat restrictions, style transitions, resource edge cases and counterexamples | Verify actual game rules and command/response evidence; ensure combat decisions use parsed metadata and outcomes |
| Survival / healing / food / rest | Own HP/resource thresholds, healing reserves, rest/sleep, hunger/thirst, status effects and fail-closed behavior | Attack unknown telemetry, insufficient supplies, inability to rest, poison/bleeding and low-resource paths | Ensure survival pre-empts all optional tasks and is consistent across planner, combat and CommandGate |
| Shops / equipment / economy | Own shop detection, buy/sell/repair/equip/bank logic, transactions, restrictions and inventory reconciliation | Test false purchase confirmation, price changes, item transfer, slot/layer/class/race/alignment restrictions | Verify transaction evidence and preserve advanced layering/enchantment knowledge until the appropriate progression stage |
| Quests / trainers / progression | Own quest parsing, quest state, turn-in, practice/training and XP/level-up synchronization | Verify giver/quest identity, prerequisites, rewards, duplicate catalog records and trainer availability | Ensure quest/training data is actionable and does not pre-empt safer/known progression; verify XP and level with authoritative score |
| Combat outcome / learning / history | Own kill confirmation, XP attribution, killtrack, flee/death history, mob intelligence and learning updates | Challenge false kills, XP-only confirmation, stale history, cap/taper errors and learning pollution | Define proof contract; reconcile outcomes with raw logs and before/after state; reject command dispatch as success |
| Test harness / CI / release | Own focused tests, integration suites, deterministic fixtures, isolated temp/DB/env, CI fixes and release candidates | Audit test validity, isolation, coverage, flakiness, hidden skips and assertion strength | Decide what each test proves; correlate test SHA to branch; recommend acceptance/rejection; never equate CI with live gameplay |
| Live gameplay / acceptance | Operate only when explicitly authorized; capture immutable raw logs, state and action traces | Independently inspect artifacts and challenge causal claims; no unsanctioned actions | Own preflight/gate review and evidence reconciliation; report go/no-go recommendation to director |
| Documentation / coordination | Supply implementation notes and source references for owned work | Supply independent audit reports, never edit another agent's report | Own master record, issue register, task allocation, report index and decision log |

### 13.3 Required engineering method for every system

For each assigned subsystem Hydrogen must produce, and Claude must independently challenge:

1. **Source-of-truth inventory:** exact DoD help/SLIST/log/source records, version/date, and provenance; distinguish documented, live-observed, user-confirmed, inferred, conflicting and unknown.
2. **Code inventory:** exact files, classes/functions, entry points, callers/callees, data contracts and execution boundaries at a pinned commit.
3. **Data-flow trace:** raw input → parser → normalized representation → DB write → DB read/query → planner/consumer → command gate → command → server response → state update → persisted evidence.
4. **Behavioral baseline:** existing tests plus a minimal reproduction of the defect; record what currently happens, not what the code comments claim.
5. **Fix proposal:** root cause, smallest safe repair, compatibility risks, affected systems, rollback and explicit exclusions.
6. **Implementation:** only after task approval; isolated branch and scratch DB; one owner; no unrelated refactor.
7. **Regression evidence:** test fails before the fix and passes after; include normal, boundary, malformed, missing/unknown, stale, duplicate, timeout, failure and recovery cases where relevant.
8. **Independent review:** Claude checks source interpretation, diff, tests and counterexamples; ChatGPT checks integration, acceptance and evidence completeness.
9. **Runtime validation:** use offline tests first; then approved isolated runtime; then bounded live test only after preflight and director authorization.
10. **Closure:** stable issue ID, commit SHA, changed files, exact test commands/results, reviewer disposition, remaining limitations and acceptance evidence.

A parser is not accepted because it parses one sample. It must preserve the complete supplied corpus and handle known format variants. A mechanic is not accepted because it appears in the DB. The runtime must retrieve and apply it correctly. A command is not accepted because it was sent. The server must confirm the outcome.

### 13.4 Task boundaries and handoff contract

Every task assignment must name: task ID; single owner; reviewer; pinned repository/branch/SHA; included files/systems; explicit exclusions; expected artifacts; tests; acceptance criteria; dependencies; and authorization level (read-only, branch implementation, merge, or live).

- **Claude → Hydrogen:** Claude submits findings and reproduction evidence; Hydrogen acknowledges, disputes with evidence, or proposes a repair. Claude does not silently patch the implementation.
- **Hydrogen → Claude:** Hydrogen submits immutable commit SHA, diff, before/after tests, and limitations. Claude reviews that exact SHA, not a moving branch.
- **Claude + Hydrogen → ChatGPT:** both submit independent evidence; ChatGPT reconciles IDs, overlap, priority and acceptance without erasing disagreement.
- **ChatGPT → director:** one concise decision brief: verified facts, disputes, risks, recommended next action, owner and the exact approval required.
- **Director → team:** authorization is scoped. Any scope expansion, overlapping edit, production mutation or live action returns for approval.

No agent may assign work to another agent, change another agent's scope, merge another agent's work, or mark another agent's task accepted without explicit director approval and the agreed review process.

### 13.5 MUD connection repository — shared discovery requirement

The director has stated that a **separate repository contains the MUD connection/runtime integration** and that Hydrogen has not been consistently aware of it. This is a critical shared-context gap. The exact repository owner/name, URL, default branch, current SHA and ownership have **not yet been independently identified in this coordination record**. Do not guess the repository name or treat the in-repository bridge as a substitute.

Known related integration inside Squishums: `mudlet/dod_bot_bridge.lua`, which has been described as the Mudlet-side bridge to BotBrain at `127.0.0.1:4765`. This is a related component, not proof that it is the separate repository the director means.

**Discovery owner: ChatGPT.** ChatGPT must identify the exact repository from verified GitHub/project references, then add its URL, branch/SHA, purpose, entry points, dependencies, data/command contract and relationship to Squishums here and in the master record. Until then, Hydrogen must treat the separate connection repository as an unresolved dependency and must not duplicate, replace or modify it based on assumptions. Claude should independently review the discovered integration boundary after it is identified.

### 13.6 Current accountability statement

If the bot parses a room, mob, item, spell, skill, quest, shop, score or combat message incorrectly, **Hydrogen owns the parser/data-path repair**; Claude independently checks whether the fix is correct against the game source and edge cases; ChatGPT verifies that the corrected information reaches the intended runtime decision and acceptance evidence.

If the bot makes the wrong decision despite correct parsed data, **Hydrogen owns the relevant planner/combat/survival/routing implementation**; Claude challenges the logic and tests; ChatGPT checks cross-system interactions and acceptance.

If a fix passes tests but fails in actual gameplay, the implementation remains unaccepted. Hydrogen diagnoses and repairs; Claude independently audits the failure; ChatGPT coordinates the incident and updates the evidence ledger; the director decides whether another live attempt is authorized.

### 13.7 Quantified work report and progress accounting
The current cross-workstream report is maintained in [ChatGPT Work Report and Quantified Roadmap — 2027-01-01](CHATGPT_WORK_REPORT_AND_QUANTIFIED_ROADMAP_2027-01-01.md). It records owners, intended outcomes, measurable acceptance criteria, open blockers, current verified output, effort ranges, and the next execution sequence.
Every agent should report progress using verified units rather than subjective completion percentages: stable issues independently accepted, regressions added and passing on a pinned SHA, preflight checks passed, and server-confirmed kills/XP/level-ups. Report implementation, review, test, and live-gameplay rates separately. Do not extrapolate calendar completion from documentation or code volume.
Current evidence baseline in that report: 12 static AUD findings (3 critical, 8 high, 1 medium); PR #68 open with no workflow runs or PR reviews returned in the refreshed checks; 0 AUD fixes accepted in the current coordination cycle; 0 new tests executed by ChatGPT in the cycle; 0 accepted live kills, kill-attributed XP gains or level-ups in the evidence reviewed. Phases A–F are estimated at 31–78+ focused person-days under explicit assumptions; Level 21–100/remort/Class 2 remain unforecastable until XP/hour, progression curve, uptime and remort rules are measured.
Update the report each work session. A completion claim must include issue ID, owner, exact commit SHA, changed paths, test command and output, independent reviewer disposition, and the acceptance evidence appropriate to the claim.
## 14. Mandatory working game-knowledge ledger
Repository source of truth: `project_knowledge/DOD_GAME_KNOWLEDGE_LEDGER.md`.
This is a mandatory pre-read for **every** ChatGPT, Hydrogen and Claude session that audits, reviews, tests, or changes gameplay behavior. Read it before interpreting code, then read the relevant original help, SLIST, runtime log, Cartobot (3) reference and user-confirmed evidence. The ledger is a navigational and normalized working reference, not a replacement for original evidence.
Every agent must:
1. Identify relevant stable mechanic IDs before tracing code.
2. Check whether the MUD offers a read-only query for a value before treating a missing bot cache as genuine unknown state (e.g. bare `practice` returns the current session balance anywhere).
3. Preserve evidence class (help, SLIST, live observation, user-confirmed, user-reported, offline test, inference, conflict, unknown), exact source location/hash and context.
4. Trace the mechanic end-to-end through parsing, storage, retrieval, state, planning, CommandGate, server response and outcome verification.
5. Update the working ledger in the same session whenever new evidence, corrections, contradictions, code implications or test gaps are found. Update the knowledge integration ledger when implementation coverage changes.
6. Never upgrade an inference, historical capture or offline test into live-verified truth. Record what sources were actually refreshed and what remains unreviewed.
ChatGPT coordinates and reconciles the ledger; Hydrogen owns implementation and regression tests; Claude independently challenges mechanics and implementation claims. Each retains its distinct role and does not silently overwrite another agent's findings.