# Squishums Master Coordination Record
**Project:** Dawn of Demise autonomous player bot  
**Repository:** `dolphinesquidhunter-star/Squishums`  
**Created:** 2027-01-01  
**Status:** Active coordination baseline — not a production acceptance or release approval  
**Owner / decision authority:** Project director (user)  
**Coordinator:** ChatGPT  
**Primary implementation engineer:** Hydrogen  
**Independent auditor:** Claude

> This document is the shared source of truth for objectives, ownership, current focus, findings, evidence quality, decisions, and acceptance. It is deliberately conservative: a report is not proof, an offline test is not live gameplay, and a proposed repair is not a completed repair.

## 1. North-star objective

Build the existing Squishums bot into a genuinely autonomous Dawn of Demise player that can:
1. Start from a legitimate Level 1 character and independently orient, explore, map, survive, identify safe targets, and fight.
2. Use class-legal spells and skills according to the actual game help and that character's SLIST, including unlocks, costs, targets, proficiency, MinPos, and combat restrictions.
3. Navigate, recover, loot, heal, rest, eat, drink, buy, sell, repair, train, equip, bank, complete quests, and recover safely from death or disconnection.
4. Progress reliably from Level 1 to Level 100.
5. Complete remort under the server's actual rules, then progress the second class to Level 100 while retaining/restoring legal skills and equipment.
6. Prove each milestone with authoritative server evidence and reproducible artifacts.

**Ultimate acceptance:** independently verified Level 1 → Level 100 → successful remort → Class 2 Level 100. Imported knowledge, database row counts, simulations, replay tests, command dispatch, CI green status, and written reports are supporting evidence only; none independently proves this objective.

**Immediate engineering milestone:** one autonomous kill confirmed by the game server, followed by independently verified XP gain and a verified level-up. Do not skip this to pursue late-game optimizations or documentation polish.

## 2. Operating model and decision rights

| Role | Responsibility | Limits |
|---|---|---|
| Project director (user) | Sets priorities, resolves trade-offs, authorizes production changes, merges, live sessions, and release decisions | Final project authority |
| Claude | Independent, evidence-led read-only audit; challenges implementation and reports | No production edits unless explicitly authorized |
| Hydrogen | Primary implementation engineer; approved repairs, integrations, tests, isolated branches/DBs | No self-certification; no unapproved production/live changes |
| ChatGPT | Architecture, coordination, reconciliation, cross-review, acceptance evaluation, defect register, suitable independent verification | Does not claim evidence it has not inspected; no unapproved production changes |

**One owner per task.** Do not have agents edit the same files or DB concurrently. Read-only review can proceed in parallel when scopes are explicit. Before implementation, reconcile overlapping findings and nominate one implementer.

**No self-acceptance.** The author may submit evidence and respond to challenges, but a different reviewer must assess it. ChatGPT maintains the integrated view; the user makes approval decisions.

## 3. Shared report and review protocol

1. **Pin the subject:** every report states repository, branch, exact commit SHA, date, scope, files/data inspected, and exclusions.
2. **Submit a separate report:** each AI writes its own report file or PR; do not overwrite another agent's findings. Keep submitted reports immutable except through dated amendments.
3. **Cite evidence:** exact path and line/function, DB table/key/record, source document/topic, test command/result, log excerpt, or live artifact. Label evidence as `CODE-INSPECTED`, `SOURCE-DOCUMENTED`, `OFFLINE-TESTED`, `REPLAYED`, `LIVE-OBSERVED`, `USER-CONFIRMED`, or `INFERRED/UNVERIFIED`.
4. **Cross-review:** another agent checks factual accuracy, completeness, reproduction, assumptions, severity, and proposed fix. Record agreement, disagreement, and unresolved questions explicitly.
5. **Reconcile:** ChatGPT updates stable issue IDs and the master status, preserving history. Do not silently reset counts or rename existing INT/T identifiers.
6. **Approve:** the user authorizes implementation or live testing where required.
7. **Implement:** one designated owner works on an isolated feature branch and scratch DB, adds regression tests, and reports exact commit SHA.
8. **Verify independently:** another agent reviews the diff and tests. Live claims require server evidence.
9. **Accept or reject:** only after the evidence meets the stated acceptance criterion. Record rejected, partial, blocked, and not-yet-tested states honestly.

### Evidence standard

- **Proposed** = idea only.
- **Reported** = an agent says it is so; not independently confirmed.
- **Code-inspected** = relevant implementation was read at a pinned commit.
- **Offline-tested** = test passed in an offline environment.
- **Live-observed** = authoritative game response captured with timestamp and character/session context.
- **Accepted** = independent review confirms the criterion and evidence.

For an action, record intent, command, pre-state, raw server response, post-state, and verifier. Unknown outcome is not success. Generic `ok`, command dispatch, or a planner transition is not proof of a game action.

## 4. Current project snapshot (as of 2027-01-01)

The following is the latest consolidated information available in the coordination conversation. Unless explicitly marked otherwise, it is **reported and awaiting independent repository/runtime verification**.

### Repository and integration state (COORD-001 report)
- Earlier baseline cited: main `74d96ed1e635bf4b39f2e374db676f9161e543fb` (2026-12-27).
- Main HEAD reported on 2026-12-31: `4fc37f0c5fec` (short SHA; 439 blobs, 33 commits ahead of the earlier baseline).
- A non-Git workspace snapshot reportedly contained 16 local modifications and 3 runtime artifacts; it was not a Git checkout. Six modified production modules were reported: `brain.py`, `ladder.py`, `parser.py`, `quests.py`, `supplies.py`, `survival.py`; three test files and seven docs/knowledge files were also modified.
- Claude PR #67 (`claude/audit-repairs`) was reported open against `dawn-of-demise-world-knowledge`, not integrated into main. It reportedly includes startup/bootstrap, redundancy-family, login takeover, and serialized live-workflow repairs. Verify current PR/branch state before relying on this snapshot.
- Several diagnostics branches and LIVE-001–LIVE-024 findings were reported as unmerged. No merge is authorized by this record.
- This coordination record is being prepared on a dedicated coordination branch; it does not authorize production changes or merging.

### Database and runtime state (COORD-001 report)
- `dod_master.db` reportedly passed SQLite quick_check and had no foreign-key violations; approximately 32.8 MB.
- Knowledge data reportedly populated: help topics/manifests (~816), help archive (~815), skills (~1,394 across 13 classes), items (~641 core / ~737 Cartobot snapshot), areas (~155 core / 46 Cartobot snapshot), rooms (~2,587 Cartobot), exits (~6,524), mobs (~888), quests (~70), and multiple knowledge/claim/search tables.
- Runtime tables reportedly empty: `rooms`, `raw_logs`, `command_log`, `quests`, `quest_announcements`, `room_spawns`, `shop_offers`, `deaths`, and `killtrack`.
- One `character_state` row for Loriska reportedly existed without actual class/level/HP/room/XP state. This is initialization, not proof of a live character session.
- No authenticated local Mudlet bridge listener at `127.0.0.1:4765` and no `dod_local_credentials.json` were reported in the inspected workspace. The server was reportedly TCP reachable and a passive banner was captured, but no commands were sent in that passive capture.
- Historical logs and transcript replays are not live gameplay. A cited replay set of 7/7 reportedly had `commands_issued=0`.

### Test state (COORD-001 and Hydrogen Interim Engineering Report)
- Python compileall reportedly passed.
- Isolated Python test batches reportedly passed 580/580 across 89 test files. Hydrogen separately reported clean reruns of 301 tests (first 40 plus knowledge fixes), 314 tests (first 44), and 280 tests (remaining 45), with no reproduction of the earlier cross-file failure.
- An earlier cross-file run reportedly showed 6 failures and 29 errors. Hydrogen attributes this to a shared temporary sandbox being deleted after a gRPC timeout while another test process was using it. Plausible, but the exact causal explanation remains **not independently proven**.
- Replay simulator reportedly passed 12/12 scenarios and 50 checks; this is synthetic/replay validation, not live gameplay.
- TypeScript tests reportedly passed 13/13; TypeScript compile and Vite build reportedly passed.
- Stage 0 preflight reportedly failed 4 of 6 checks: no pre-Stage1 DB backup, incomplete `character_state` fields, zero raw logs, and missing/unknown kill-switch state/command log. This remains a blocker for safe live progression until rerun and passed in an isolated scratch environment.

## 5. Initial reports and current findings

### 5.1 Hydrogen — COORD-001 Project State Reconciliation
**Status:** Report delivered; ChatGPT reviewed its contents, independent Claude verification pending.  
**Scope:** repo/workspace/branch/PR inventory, test results, DB state, bridge/runtime availability, T-01–T-32 roadmap.  
**Main conclusions reported:**
- The repository has materially advanced since the earlier baseline, but local workspace changes, branches, and PRs are not all integrated.
- Knowledge tables are substantially populated, while runtime evidence tables are empty.
- Offline test coverage is broad, but Stage 0 preflight and authenticated live progression remain blocked.
- T-22 was reported fixed; T-11, T-15, T-19, and T-30 partial; 25 other roadmap items open; T-31 and T-32 blocked. These are Hydrogen's classifications, not yet independently accepted.

**Key open technical items reported (preserve original T IDs):**
- T-01: incomplete KV key scoping/persistence.
- T-02: fail-open/unsafe unknown-vitals and area readiness behavior; mapper level bypass.
- T-03: Create Spring legality/resource checks and no-heal-reserve handling.
- T-04: potion-round helper has no callers.
- T-05–08: traps, hallucination/desync, docking vs arrival, room identity/verification edges.
- T-09: unified adjacency includes incomplete/conflicting exits.
- T-10: unconditional success expression and hunt/hunting key mismatch.
- T-11: shop/gear guards and false-positive gear-run handling remain partial.
- T-12–14: blind move/travel dicts, recall verification, potion stomach gate, generic `ok` treated as success.
- T-15: repair state/readback partial.
- T-16: XP taper helper has no callers.
- T-17–18: remort eligibility and equipment restoration/confirmation.
- T-19: class penalty/snapshot handling partial.
- T-20–21: Cartobot importer and hardcoded/missing web-map passages/spawn data.
- T-22: world-intelligence canonical write path reported fixed.
- T-23–27: advisories/mob intelligence not reliably affecting route/hunt/planner; missing defaults and dropped priorities.
- T-28–29: map rendering escaping and hardcoded path/simulation limitations.
- T-30: documentation/report traceability partial.
- T-31: Stage 0 preflight blocked.
- T-32: live progression and unresolved mechanics blocked.

**Important caveat:** T-01–T-32 classifications must be checked against the current main commit and Claude's independent findings before repairs are assigned. Do not treat the roadmap summary as current truth without pinning the inspected SHA.

### 5.2 Hydrogen — Interim Engineering Report (INT-01–INT-12)
**Status:** Report delivered; ChatGPT reviewed; Claude cross-review pending.  
**CI/live workflow findings reported:**
- Baseline workflow run 53083281003 reportedly authenticated Testi at Level 2, obtained a gleaming mace at Gurg's Smithy, and moved to #1605 (SE Outer Courtyard), but recorded zero verified kills, XP, or level-ups. The reported mace acquisition lacks complete purchase proof (coin debit + inventory confirmation), so do not count it as an accepted purchase.
- Runs 53084326457, 53084013007, and 53084884141 failed at their progression steps; runner logs/artifacts could not be inspected because API access returned 403/401.
- Offline run 53085048045 passed web-workbench but failed Python full-suite step; offline only.
- Hydrogen's current evidence review found no verified server kill, XP gain, or level-up beyond the Level 2 baseline.

**Concrete findings reported:**
- **INT-06 / T-02 — HIGH/CRITICAL safety:** damaged Level 1 character with no known healing reserve can receive `continue=False` / `restock_heals`, but planner fall-through can still move into training/hunting when restock is impossible. The `no_heal_reserve` condition is not treated as a vital deficit.
- **INT-07 / T-03 — HIGH:** unknown practice points or no mapped trainer can schedule training, then fail with `trainer_not_found` and incur a long backoff.
- **INT-08 / T-10/T-11 — CRITICAL correctness:** orchestrator expression `bool(after_prog.get("progressed")) or True` marks a step successful unless a separate failure flag is set, even when no progress occurred.
- **INT-09 / T-09 — HIGH:** unified adjacency reportedly does not filter incomplete/conflicting exits.
- **INT-10 — HIGH progression:** area-wide average/minimum readiness can reject an entire area even when safe low-level mobs exist in specific rooms; per-room safe-candidate selection may be needed.
- **INT-11 — MEDIUM:** level-up score refresh appears startup-only; regex level updates may not force a fresh authoritative score.
- **INT-04 — LOW/MEDIUM hygiene:** a test mutates `PYTHONPATH` directly; no actual failure demonstrated.
- **INT-05:** startup/login issues overlap Claude PR #67; defer overlapping implementation until Claude review.
- **INT-03:** clean isolated test reruns passed; sandbox-deletion explanation is not yet independently proven.
- Additional potential overhead: post-travel mob inspection of the first mob before planning; assess with evidence, do not assume it is harmful.

**ChatGPT triage:** prioritize INT-06 and INT-08 first because of safety and false-success risk; then INT-07, INT-10, INT-09, INT-11, and INT-04. This is a proposed order, not implementation authorization. Avoid parallel changes that overlap Claude PR #67 or the T-register items until COORD-002 reconciliation.

### 5.3 Hydrogen — COORD-003 Gameplay Acceptance & Proof Plan
**Status:** Plan delivered; ChatGPT reviewed as a useful working specification; not proof of gameplay and not a live test.  
**Scope:** 18 lifecycle stages, checkpoints at Levels 10/25/50/75/80/90/100, remort, Class 2 Level 100, action evidence rules, safety preflight, initial live protocol, metrics, instrumentation gaps.
**Accepted principles:**
- Verify every action using authoritative game response and before/after state.
- Keep unknown outcomes from being counted as success.
- Use isolated Testi/scratch DB, backups, kill switch, paced commands, immutable raw logs, and explicit stop conditions for any authorized live test.
- Distinguish offline, replay, synthetic, and live evidence.
**Corrections already made to the plan:**
- A universal requirement of six worn slots at Level 10 was withdrawn; equipment legality/utility matters, not a simplistic slot count.
- Late-game layered equipment/enchantment is not an immediate milestone.
- Safety and progression thresholds are proposed policy until empirically validated.
- Stage 0 failure must be resolved before a live progression run.
- No live test was actually performed as part of COORD-003.

### 5.4 Claude — COORD-002 independent verification
**Status: PENDING — no Claude report has been received in the information available when this document was created.**  
Claude was assigned read-only verification of COORD-001, including repo/branches/PRs, workspace changes, PR #67 integration status, T-01–T-32, deep dives into T-02/T-03/T-09/T-10/T-14/T-17/T-18/T-19/T-27, test-order pollution, Cartobot (3) behavioral comparison, live progression evidence, branch overlap/integration risks, and prioritized remediation. Required A–I deliverables were requested.
**Rule:** do not invent Claude findings or mark its audit complete. When delivered, append the report's actual conclusions, evidence, disagreements, and disposition here or link the separately committed report. Preserve Claude's exact issue IDs and commit SHA.

### 5.5 Hydrogen — mechanics and knowledge-integrity audit
**Status: ASSIGNMENT PREPARED; delivery not confirmed.**  
The proposed read-only assignment covers all available help topics/captured help/hlist, all 13 class SLISTs, logs, and knowledge DB records; source-to-DB completeness; mechanics provenance; knowledge-to-code-to-command traceability; Cartobot (3) comparison; and Level 1–20 blockers first, with midgame/later-game findings separated. It must not build a new subsystem or duplicate Claude's code audit.
**Do not treat this as a delivered report until Hydrogen's actual output is received.**

### 5.6 ChatGPT — initial integration review
**Status:** Initial synthesis completed from the reports and context available; independent source-code inspection of all cited lines is still outstanding.
- The highest-risk immediate defects are the healing-gate fall-through (INT-06/T-02) and false-success accounting (INT-08/T-10/T-11).
- Premature training (INT-07), starter-zone selection (INT-10), and unsafe graph adjacency (INT-09) plausibly prevent reliable early progression.
- The reported knowledge DB population does not establish that the runtime can retrieve and apply the information; the knowledge-to-action chain remains a major audit target.
- The live evidence currently available in these reports does not establish a verified kill, XP gain, or level-up beyond the Level 2 baseline.
- The earlier 6-failure/29-error cross-file test result should not be labelled a product defect until reproduced in a clean, isolated, single-process run; the reported cleanup race is plausible but not proven.
- PR #67 and diagnostic branches must be checked for current state and overlapping fixes before assigning code changes.
- The first real gameplay proof remains the first autonomous kill, XP verification, and level-up—not a larger report or another simulation.

## 6. Current focus — work in this order

### FOCUS-1: Establish a trustworthy shared baseline
- Receive Claude COORD-002 and reconcile it with Hydrogen COORD-001/INT findings.
- Pin current main SHA, active branch/PR heads, workspace changes, and which fixes are actually integrated.
- Resolve whether PR #67 and diagnostic branches overlap or conflict; do not merge without user authorization.
- Keep a single stable master register; preserve T-01–T-32 and INT-01–INT-12.

### FOCUS-2: Complete the mechanics/knowledge integrity audit
- Confirm whether Hydrogen received and is executing the mechanics audit assignment.
- Inventory source help topics, captured help, hlist, and all 13 class SLISTs; identify missing or truncated topics and class coverage.
- Trace critical early-game mechanics from source → DB → code consumer → command → server response.
- Reconcile Cartobot (3) behavior with Squishums for concrete tasks, especially shopkeeper discovery, shop listing, food acquisition, and verified purchase.
- Separate confirmed game rules, user-confirmed rules, observed behavior, and unresolved questions.

### FOCUS-3: Remove early-game blockers safely
After cross-review and user approval, first address:
1. INT-06/T-02 healing/rest safety fall-through.
2. INT-08/T-10/T-11 false-success accounting.
3. INT-07/T-03 premature/unsupported training.
4. INT-10 safe per-room starter hunting selection.
5. INT-09/T-09 graph filtering for incomplete/conflicting exits.
6. INT-11 authoritative score refresh after level-up.
7. INT-04 test environment hygiene if confirmed useful.
Do not let multiple agents modify the same modules concurrently. Keep one implementation owner per repair group and require focused regression tests.

### FOCUS-4: Pass Stage 0 before live progression
- Use a scratch DB and isolated Testi profile; do not use Loriska's production DB or overwrite user data/logs/help.
- Create and verify a pre-Stage1 DB backup.
- Verify required character-state fields, raw log capture, command log, kill switch, and stop path.
- Confirm local bridge/runtime/credentials are genuinely available to the authorized test environment.
- Run offline tests and focused regressions on the exact pinned commit.
- Require explicit user authorization before any live command session. Do not infer authorization from this document.

### FOCUS-5: First bounded live proof
Only after Stage 0 passes and the user authorizes:
1. Authenticate and synchronize actual character state.
2. Verify room identity/VNUM and current HP/resources/inventory/score.
3. Select a demonstrably safe target using actual consider evidence and room context.
4. Execute through CommandGate only.
5. Capture raw server response and prove the mob is dead and absent.
6. Verify server XP gain and fresh score/level state.
7. Stop safely, preserve artifacts, and independently review.
No repeated blind attempts. Apply explicit stop conditions for deaths, repeated failed/no-op commands, prolonged idle/no progress, unexpected prompt/GM/player interaction, parser failure, or kill-switch event.

## 7. What remains before moving forward

“Moving forward” means authorizing the next stage of autonomous progression, not merely starting another code task.

| Gate | Required evidence | Current status |
|---|---|---|
| G0 — source/repo baseline | Current SHA, branch/PR state, workspace diff, report provenance reconciled | PARTIAL / refresh required |
| G1 — independent audit | Claude COORD-002 delivered and reconciled | BLOCKED — pending |
| G2 — mechanics/knowledge integrity | Complete help/SLIST/source-to-DB-to-code audit, including all 13 classes and early-game mechanics | BLOCKED — delivery unconfirmed |
| G3 — critical early-game safety | INT-06 and related fail-closed behavior repaired, focused tests pass, independent review accepts | OPEN |
| G4 — truthful outcome accounting | INT-08 false success removed; non-progress and unknown outcomes remain failures/unknown; tests pass | OPEN |
| G5 — early-game decision reliability | INT-07/INT-10/INT-09/INT-11 addressed or explicitly dispositioned with evidence | OPEN |
| G6 — Stage 0 runtime readiness | Scratch DB backup, complete runtime state/logging, kill switch and bridge verified; all checks pass | BLOCKED — prior report 2/6 |
| G7 — first live kill | Server-confirmed kill, raw log, mob disappearance, no false success | NOT ACHIEVED in evidence reviewed |
| G8 — first XP and level-up | Server XP line and fresh score/level confirmation | NOT ACHIEVED in evidence reviewed |
| G9 — sustained early progression | Repeated autonomous safe cycles, Level 1–20 progression, supplies/training/navigation/recovery proof | NOT ACHIEVED |
| G10 — mid/late game and remort | Level 100, server-accepted remort, Class 2 Level 100, retained/restored skills and gear | NOT ACHIEVED |

No stage may be marked complete solely because an agent reports that code was changed or tests passed. Update each gate only with the specified evidence and independent review.

## 8. Stable finding register — initial snapshot

| ID | Finding / subject | Initial severity | State |
|---|---|---:|---|
| INT-06 / T-02 | No-heal-reserve safety fall-through | Critical | Reported; reproduce/review |
| INT-08 / T-10/T-11 | Orchestrator success expression can be unconditionally true | Critical | Reported; inspect/test |
| INT-07 / T-03 | Unknown practice points/no trainer can trigger training | High | Reported; inspect/test |
| INT-10 | Area-wide readiness may reject safe starter rooms | High | Reported; reproduce |
| INT-09 / T-09 | Incomplete/conflicting exits in unified adjacency | High | Reported; inspect/test |
| INT-11 | No authoritative score refresh after level-up | Medium | Reported; inspect |
| INT-04 | Test mutates PYTHONPATH directly | Low/Medium | Hygiene concern; no failure proven |
| INT-03 | Cross-file test failure and alleged sandbox cleanup race | Medium | Clean reruns pass; exact cause unproven |
| T-31 | Stage 0 preflight | Blocker | Reported failed 4/6 |
| T-32 | Authenticated live progression and unresolved mechanics | Blocker | Not verified |
| COORD-002 | Claude independent audit | — | Pending |
| Mechanics audit | Hydrogen knowledge-integrity report | — | Assignment delivery unconfirmed |

This is a starting register, not a complete or independently verified inventory. Keep historical IDs stable; add new IDs only when no existing issue covers the finding. When duplicates are discovered, cross-reference rather than erase history.

## 9. Scope boundaries and known mechanics

- Preserve and improve the existing Squishums project; do not create a parallel bot or unnecessary subsystem.
- CommandGate remains the sole authorized live command execution path.
- No production code, default-branch merge, master DB mutation, credentials change, or live test without the appropriate explicit authorization.
- Use feature branches, isolated test workspaces, and scratch DBs. Never overwrite logs/help/DB or user data.
- Cartobot comparison must use the current Cartobot (3) source as the primary comparator; do not silently substitute older snapshots.
- The actual game help and class SLIST are authoritative for spell/skill unlocks, costs, target rules, MinPos, and fighting restrictions. Generic MUD assumptions are not acceptable.
- User-confirmed corrections to preserve: Word of Recall works at resting threshold; asleep characters cannot cast; Create Spring's fighting legality depends on SLIST MinPos; `identify` is for items and `consider` for mobs; Bark Skin is a damage-reducing buff; shopkeeper “hands you” text can mean a successful purchase or quest transfer and must be interpreted in command context.
- Advanced equipment has extensive layering, with class/race/alignment/item-flag restrictions and possible high-level Mage/Druid enchantment dependencies. All classes have the same overall equipment capacity; do not assume one item per conventional slot. This is later-game knowledge (roughly midgame or later), not an immediate implementation task. Preserve source evidence and defer optimization until progression justifies it.
- Do not use simplistic universal equipment-slot counts as level-up acceptance criteria.

## 10. Required format for all future reports

Each report must include:
1. Report ID, author, date, branch, exact commit SHA.
2. Scope and explicit exclusions.
3. Executive findings with severity and evidence class.
4. Exact paths/lines/functions and DB/source record identifiers.
5. Reproduction steps and exact test commands/results.
6. Root cause, impact on autonomous gameplay, and affected lifecycle stage.
7. Recommended repair and regression acceptance criteria.
8. Existing INT/T IDs affected; new IDs only if necessary.
9. Overlap/conflict with other agents' work.
10. Unresolved questions, limitations, and what was not verified.

Cross-review must state **AGREE**, **DISAGREE**, or **PARTIAL** for each material finding and explain why. Record author response separately; do not silently replace the original finding.

## 11. Immediate next actions

1. Obtain Claude's actual COORD-002 report; do not fill in its findings in advance.
2. Confirm whether Hydrogen has received and begun the mechanics/knowledge audit assignment; request the report only if it is already assigned.
3. Refresh current main/PR/branch state and pin exact SHAs before any repair decisions.
4. Reconcile INT-06, INT-08, INT-07, INT-10, INT-09, and INT-11 against Claude's code inspection.
5. Select one owner per approved repair, add regression tests, and obtain independent review.
6. Re-run Stage 0 in an isolated scratch environment; no live progression until every preflight requirement passes and the user authorizes it.
7. Keep the first live objective narrow: one safe autonomous kill, then XP, then level-up.

---

## Change log

- **2027-01-01:** Initial coordination baseline created from COORD-001, Hydrogen's Interim Engineering Report, COORD-003, and ChatGPT's synthesis available in the coordination conversation. Claude COORD-002 and Hydrogen's mechanics audit are explicitly marked pending/unconfirmed. No production code, DB, or default-branch changes are included in this document.


## 12. Companion operating charter

The detailed role allocation, evidence-qualified strengths, responsibility boundaries, work-allocation matrix, cross-review rules, ChatGPT's recommended next steps, and guidance for the project director are maintained in the companion document:

- [AI Responsibilities and ChatGPT Next Steps](AI_RESPONSIBILITIES_AND_CHATGPT_NEXT_STEPS.md)

The companion charter is part of this coordination baseline. If role ownership changes, update the charter and record the decision here. The project director retains final authority; all strength claims remain subject to periodic reassessment against actual results.

- **2027-01-01:** Added the companion AI responsibility charter and ChatGPT next-step plan on the coordination branch. No production code, database, or live gameplay was changed.


## 13. Daily progress and next-priorities report

The current daily record of coordination work, carried-forward technical findings, evidence gaps, and the ordered next priorities is maintained here:

- [Daily Progress and Next Priorities — 2027-01-01](DAILY_PROGRESS_AND_NEXT_PRIORITIES_2027-01-01.md)

This report distinguishes GitHub documentation work verified during the coordination session from Hydrogen findings that remain report-derived and Claude/Hydrogen assignments that are still pending or unconfirmed. Refresh its time-sensitive repository and branch facts before implementation.

- **2027-01-01:** Added the daily progress report and linked it from the master coordination record.


## 14. Hydrogen mechanics and knowledge-integrity audit received

On 2027-01-01, Hydrogen supplied an interim read-only mechanics and knowledge-integrity audit. The detailed report is maintained at:

- [Hydrogen Mechanics and Knowledge-Integrity Audit](HYDROGEN_MECHANICS_AND_KNOWLEDGE_INTEGRITY_AUDIT.md)

New findings are tracked as MECH-01..MECH-21; existing INT-01..INT-12 and T-01..T-32 remain unchanged. The report materially strengthens the evidence base for source/SLIST/database/runtime traceability, but its findings remain interim and report-derived pending pinned-SHA verification, exact DB/source inspection, regression tests, and independent review.

**Immediate implications:** prioritize INT-06/T-02, INT-08/T-10/T-11, INT-07/T-03, INT-10, INT-09/T-09, and early-game MECH-09/11/12/03/10. Do not treat additional raw data import as the primary answer: the reported gap is that existing knowledge is missing, inaccurate, disconnected, or unused by runtime decision paths.

**Important comparator caveat:** Hydrogen reports that the exact Cartobot (3) archive was absent from its inspected workspace and used an older on-disk Cartobot source for comparison. This does not satisfy the director's Cartobot (3) requirement. Obtain and inspect the exact Cartobot (3) source before accepting comparative claims or porting behavior.

The report also identifies MECH-18/19 (layered equipment and enchanting) as later-game requirements. Preserve the knowledge, but defer implementation until the Level 1–20 loop is reliable.

- **2027-01-01:** Added the interim mechanics audit to the coordination record. No production implementation or live gameplay was authorized by receipt of the report.


## 15. Binding AI ownership and system responsibilities

The companion charter now contains the binding system-by-system responsibility matrix, engineering method, handoff rules and scope boundaries:

- [AI Responsibilities and ChatGPT Next Steps](AI_RESPONSIBILITIES_AND_CHATGPT_NEXT_STEPS.md), Sections 13.1–13.6.

**Accountability:** Hydrogen owns parsing, mechanics implementation, code correctness, integration and regression tests for assigned systems. Claude independently audits the source interpretation, code paths, tests and fixes. ChatGPT owns cross-system architecture, issue/evidence reconciliation and independent acceptance assessment. The project director owns priorities and authorization. No implementation author self-certifies.

**Important shared dependency:** the director has stated that a separate MUD connection/runtime repository exists and Hydrogen has not been consistently aware of it. Its exact GitHub identity is not yet verified. ChatGPT owns discovery and documentation; all agents must not guess its identity or duplicate/modify it until verified. The Squishums-side `mudlet/dod_bot_bridge.lua` is a known related component, not a substitute for identifying the separate repository.

- **2027-01-01:** Expanded role charter and master record with detailed system ownership, test/verification boundaries, task handoff contract and separate MUD connection repository discovery requirement.


## 16. ChatGPT independent pinned-main code audit

ChatGPT completed a static code and test-coverage review at Squishums `main@4385d0ddcbd5dd34f79ee9a22b623421216fe49a`. The full report, including file blob SHAs, line references, test gaps, cross-references and proposed acceptance tests, is maintained at:

- [ChatGPT Independent Code Audit — AUD-001](CHATGPT_INDEPENDENT_CODE_AUDIT_2027-01-01.md)

The audit identifies 12 findings, including mandatory healing-reserve fall-through, missing-room fail-open target acquisition, inconsistent room safety across hunt paths, crowd classification, stale room mob observations, variety-cycle combat bypass/false kill attribution, weak consider identity matching, area-wide candidate suppression, unknown practice-point scheduling, unknown-HP combat policy conflict, and missing ordinary pre-combat buff preparation.

These are code-inspected findings at the pinned SHA, not live-reproduced defects. Existing INT/T/MECH IDs remain unchanged; AUD IDs are cross-references only. Claude is the independent challenger; Hydrogen owns approved repairs and regression tests; ChatGPT reconciles and verifies acceptance. No production code or live gameplay was changed.

- **2027-01-01:** Added pinned-main independent code audit and linked it from the master coordination record.


## 17. Cartobot (3) source replacement — PR #68

- **PR:** [#68 Replace legacy Cartobot sources with authoritative Cartobot (3)](https://github.com/dolphinesquidhunter-star/Squishums/pull/68)
- **Branch:** `chatgpt/cartobot-source3-authoritative-20270101`
- **Commit:** `6a43fca3c108e9dc5738c73ffafc0c947c4c9575`
- **Authoritative archive:** root `cartobot-src (3).zip`, Git blob `9026a82204a4a85fb9b59ad85bef33e1512c68e0`, SHA-256 `23fa681d32e48bf683243a11c573c7abf35ce71676510c53c0703381f0c93fee`.
- **Replacement scope:** PR deletes the Cartobot (1) archives, extracted legacy `cartobot/` source files and old embedded text bundle; it preserves world/site capture data, Squishums importer/web modules and the screenshot workflow. Importer resolution is changed to require Cartobot (3), and its test is updated to parse the ZIP.
- **Current status:** PR open and GitHub reports it mergeable/clean. The repository currently has no Python test CI workflow; no checks were triggered for this PR. I did not merge it or claim the importer suite passes. Hydrogen's implementation/test ownership applies: run the focused importer tests and broader relevant suite on this exact SHA, then Claude independently reviews the result. Merge only after the test evidence is available.
- **2027-01-01:** Created PR #68 to replace legacy Cartobot sources with the exact upstream Cartobot (3) archive.


## 18. ChatGPT work report, quantified roadmap and forecast

The current workstreams, owners, deliverables, acceptance measures, audit inventory, verified session output, throughput limitations, effort ranges, progression gates and next execution tasks are documented in:

- [ChatGPT Work Report and Quantified Roadmap — 2027-01-01](CHATGPT_WORK_REPORT_AND_QUANTIFIED_ROADMAP_2027-01-01.md)

**Current measurable status:** 12 static AUD findings (3 critical, 8 high, 1 medium); PR #68 remains open pending focused tests and independent review; 0 AUD fixes accepted in this coordination cycle; 0 new tests executed by ChatGPT in this cycle; 0 accepted live kills, kill-attributed XP gains or level-ups in the evidence reviewed. These are evidence counts, not an estimate of total code completion.

**Forecast discipline:** phases A–F are estimated at 31–78+ focused person-days under stated assumptions. Level 21–100, remort and Class 2 cannot yet be responsibly forecast because verified XP/hour, level XP curve, uptime, survival/recovery rate and remort mechanics are not measured. Calendar dates must not be inferred from documentation throughput. Recalculate after at least three completed repair/review/test batches and two controlled live sessions.

- **2027-01-01:** Added the quantified work report and linked it here. No production code, database, default-branch or live-gameplay changes were made.

## 19. Supplemental ChatGPT source audit
The work report now includes Section 12 with additional direct source inspection of the current `main` file blobs:
- Planner healing-reserve fall-through and unknown practice-point scheduling (AUD-001 / AUD-009).
- Persisted room mob observations promoted to confirmed presence without an occupancy-age check; broad consider matching and crowd count behavior (AUD-004 / AUD-005 / AUD-007 / AUD-012).
- Positive CommandGate protections: kill switch, global lockout, blocked-exit checks, cooldown, repeat suppression, redundancy checks, transport dispatch and outcome logging.
- Additional confirmation of the variety-cycle direct-kill/false-attribution concern and missing-room safety bypass (AUD-002 / AUD-006).
These are source-inspected confirmations at the cited file blob SHAs, not live reproductions. Repository-wide proof that all transport calls exclusively pass through CommandGate remains open. No tests were executed and no production fixes were made.
- **2027-01-01:** Appended supplemental source audit and evidence limitations to the ChatGPT work report.
## 20. Complete DoD help sweep reviewed — practice-point source-of-truth correction
ChatGPT read the full 822/822 topic capture in Library file `egg (1).txt` (17,082 lines; completion marker at line 17081), plus `GPTR.txt` containing HELP SKILLS, HELP SLIST and HELP PRACTICE, and the captured runtime practice output.
**Authoritative rule:** bare `PRACTICE` returns current skill/spell percentages and can be checked anywhere. `PRACTICE <skill>` is the spending operation and requires a guild master. `PRACTICE SHOW` supports category listings. The server explicitly reports remaining sessions in the output. There is no game-mechanics justification for an unknown practice-point balance.
**AUD-009 corrected:** `None` is a Squishums synchronization/freshness failure. `skills.py` can mark sync successful when skill rows parse even if the count is absent; training swallows a failed bare-practice query and can continue with `None`; planner explicitly treats `None` as eligible; level-up code nulls the old count and invokes training without first requiring the authoritative new count. Existing tests cover the happy path but not incomplete/failed sync blocking spending.
Required behavior: exact count required for successful sync; bare practice queried at startup/reconnect/after level-up/before spending; failed/partial/missing count means synchronize or stop, never spend; only a fresh positive balance permits `practice <skill>`; refresh balance after spending. The detailed source trace and regression criteria are in Section 13 of [ChatGPT Work Report and Quantified Roadmap](CHATGPT_WORK_REPORT_AND_QUANTIFIED_ROADMAP_2027-01-01.md) and the AUD-009 addendum in the independent audit.
No production code was changed and no tests were run as part of this correction.
### Help and SLIST corpus accounting
The 822/822 help sweep is a completed request sequence, not 822 distinct accessible bodies. The ingestion manifest reports 817 distinct/dispositioned topics, 5 duplicate HLIST entries, 814 captured, 1 immortal-only, 1 pending and 1 refused, with 2 unresolved entries; 2,426 unparsed segments were retained. A separate 2026-12-20 SLIST capture is recorded as 13 classes / 1,394 rows. `GPTR2.txt` was read and supplies a separate detailed Cleric SLIST through Level 100. These are historical captures, not live verification. Full accounting is in Section 13.4 of the work report.
## 21. Mandatory working Dawn of Demise game-knowledge ledger
Created `project_knowledge/DOD_GAME_KNOWLEDGE_LEDGER.md` as the shared, durable mechanics reference. It is now the mandatory pre-read for every ChatGPT, Hydrogen and Claude audit/review/test/implementation session involving gameplay. `project_knowledge/README.md` and `docs/coordination/AI_RESPONSIBILITIES_AND_CHATGPT_NEXT_STEPS.md` now explicitly require it.
The ledger includes stable mechanic IDs; evidence/confidence labels; source register and coverage distinctions; command/query semantics; character, SLIST, MinPos and spell rules; position/combat/target safety; survival/food/recovery; economy/equipment/enchanting; shops/traps/progression; code-audit links; open questions; and a per-session refresh checklist.
Key policy: before treating a missing bot field as unknown, determine whether DoD offers a safe read-only query. Example `CMD-001`: bare `practice` returns the remaining practice-session balance anywhere. A null cached balance is a Squishums synchronization failure, not a game limitation. Practice spending must be blocked until a fresh explicit positive count is parsed.
The existing `KNOWLEDGE_INTEGRATION_LEDGER.md` also now contains the practice-query-to-code trace and required regression cases. Evidence classes remain distinct: help-documented, SLIST-documented, live-verified, user-confirmed, user-reported, offline-verified, inferred, conflicting and unknown.
- **2027-01-01:** Created the working game-knowledge ledger and made it a mandatory pre-read across AI roles.

### 2027-01-01 ChatGPT execution checkpoint — AUD-009
Draft remediation PR #69 is open against `main` from `chatgpt/aud009-practice-balance-fail-closed-20270101`. It gates skill practice on a fresh authoritative bare-`practice` count, rejects skill-only partial sync, refreshes after each spend, invalidates stale balance on failed sync, and removes level-up's stale-zero-to-NULL behavior. One planner eligibility bypass (`None` still schedules skill training) remains outstanding and is explicitly not marked fixed. No exact-head CI run/status was available and no tests were executed locally; PR is draft/unaccepted. No production/live changes.

## 22. Mandatory cross-repository AI access and file index

All AI agents must use the shared repository access protocol and file index before starting or continuing project work:

- [AI Shared Repository Access and File Index](AI_SHARED_REPOSITORY_ACCESS_AND_FILE_INDEX.md)

This index identifies the three required repositories (Squishums, Carto, and Squishums-private-data), their distinct roles, expected source locations, private-data safeguards, mandatory session-start procedure, agent-by-agent access verification matrix, and report/handoff requirements. It also records the LIVE-025 safety handoff and current known coordination blockers.

**Critical limitation:** adding this document does not grant GitHub access or automatically synchronize files into Claude, Hydrogen, or other agent environments. Each agent must verify authenticated read access to each repository and required Git LFS objects, enumerate the relevant file tree, and report exact refs/commit SHAs and files actually inspected. The access matrix must remain marked unconfirmed until that evidence is supplied. Do not claim all agents have all files merely because this index is available.

The director must grant the appropriate read-only repository/team permissions or provide an approved secure access method. Do not make the private-data repository public or copy its full database/credentials into the public repository. Keep the coordination index in Squishums and sensitive operational data in Squishums-private-data.

- **2027-01-01:** Added mandatory cross-repository access/index protocol and linked it from the master coordination record. No production code, operational database, credentials, workflows, or live game state were changed.
