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
- PR #67 and diagnostic branches must be checked for current state and overlapping fixes before assigning code changes.- The first real gameplay proof remains the first autonomous kill, XP verification, and level-up—not a larger report or another simulation.## 6. Current focus — work in this order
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


## 23. Mandatory AI coordination-ledger protocol and explicit work ownership

**Effective immediately for every AI session and work batch.** This section supplements Sections 2–3, 15 and 22; it does not replace them.

### 23.1 Mandatory pre-work read order

Before any AI researches, audits, reviews, tests, implements, or delegates work, it must read and acknowledge the current versions of:

1. This master coordination record — objective, decisions, current assignments, audit results, blockers and priorities.
2. [AI Responsibilities and ChatGPT Next Steps](AI_RESPONSIBILITIES_AND_CHATGPT_NEXT_STEPS.md) — role boundaries, system ownership and handoff rules.
3. [AI Shared Repository Access and File Index](AI_SHARED_REPOSITORY_ACCESS_AND_FILE_INDEX.md) — repository roles, access requirements and source locations.
4. `project_knowledge/DOD_GAME_KNOWLEDGE_LEDGER.md` — authoritative DoD mechanics, evidence classes and session checklist.
5. `project_knowledge/KNOWLEDGE_INTEGRATION_LEDGER.md` — source-to-database-to-runtime integration requirements.
6. The current audit/work report linked from this record, plus the exact issue/PR or work-package record being continued.

The agent must record the exact branch/commit SHA it read, the assigned work-package ID, permitted files/systems, excluded work, and expected deliverable. If a required document or repository is inaccessible, stale, or inconsistent, stop and report the access/context blocker; do not reconstruct missing instructions from memory or guess.

### 23.2 Role ownership and decision rights

| Agent / person | Single accountable responsibility | Must not do |
|---|---|---|
| Project director (user) | Final priorities, scope changes, production/live authorization, merge and release decisions | Be treated as having authorized an action merely because it appears in a proposal |
| ChatGPT | **Coordination-ledger owner and integration coordinator**; maintain the master record, assign/reconcile work-package ownership when authorized, maintain stable finding IDs and priority order, prevent overlap, reconcile reports, challenge unsupported claims, define acceptance criteria, and independently assess returned evidence | Claim another agent was contacted or reviewed work without evidence; silently change scope or mark its own work independently reviewed |
| Claude | Independent read-only auditor and adversarial reviewer; verify source interpretation, trace paths, challenge tests and implementation, identify omissions and disagreements | Implement or modify the same assigned files; accept its own findings or another agent's fixes |
| Hydrogen | Designated implementation engineer for explicitly approved work packages; implement scoped repairs, integration and regression tests on isolated branches/DBs; return exact evidence | Expand scope, change authoritative data or architecture unilaterally, overlap another implementer's files, perform unapproved live/production actions, or self-certify |

ChatGPT is responsible for coordinating other AIs **through this ledger**: checking assignments before work, recording the owner and scope, tracking returned reports, resolving overlaps, and ensuring the next agent receives the complete current context. A role description alone is not an assignment. No agent is presumed active or contacted until an actual handoff/report exists.

### 23.3 Required work-package contract

Every cross-agent assignment must have a stable ID and record all of the following before work starts:

- **Objective and priority:** the specific defect or deliverable and why it matters to autonomous DoD progression.
- **Accountable owner:** exactly one implementer or auditor; name the independent reviewer separately.
- **Baseline:** repository, branch, full commit SHA, and any relevant database/schema version.
- **Read/write boundary:** exact files, modules, tables or systems the agent may inspect or modify.
- **In scope / out of scope:** explicit inclusions, exclusions, and adjacent work that must not be started.
- **Dependencies and overlap check:** related finding/issue/PR IDs, other agents' active files, and prerequisite decisions.
- **Required evidence:** source references, DB keys/records, test paths and commands, baseline reproduction, fixed result, regression results, CI and/or live evidence as applicable.
- **Acceptance criteria:** observable conditions that must be met; who independently reviews them.
- **Return format:** changed paths and diff/commit SHA (if implementation), test output, unresolved questions, risks, and updated status.

No two agents may implement the same files or mutate the same DB concurrently. Parallel read-only reviews are allowed only when their scopes and baselines are explicit. When scopes overlap, ChatGPT must reconcile them and designate one owner before implementation. If a task is not authorized, it remains proposed/blocked, not assigned/in progress.

### 23.4 Mandatory status vocabulary

Use only evidence-accurate states: `PROPOSED`, `ASSIGNED`, `IN_PROGRESS`, `RETURNED`, `CODE_INSPECTED`, `OFFLINE_TESTED`, `CI_VERIFIED`, `LIVE_OBSERVED`, `INDEPENDENTLY_REVIEWED`, `ACCEPTED`, `REJECTED`, or `BLOCKED`. These are not interchangeable. Record partial results and disagreements without deleting prior history. ChatGPT updates this master record when an assignment is made, returned, re-scoped, reviewed, accepted, rejected or blocked. Agent reports remain separately attributable; the master record links and reconciles them rather than rewriting their authorship.

### 23.5 Binding project-wide do's and don'ts

**Do:**
- Preserve the existing self-contained Squishums MUD client, built-in bot and built-in authoritative MUD database.
- Treat verified Cartobot website-capture facts as authoritative source knowledge. The captured room VNUMs, area VNUMs/ranges, room-to-area relationships and mapped topology must align and be used as captured; do not demote them to speculative data or demand live rediscovery of static site facts.
- Trace every knowledge path end to end: captured source → persisted database record → indexed retrieval → planner/mapper/hunting/quest/shop/equipment decision → guarded command → authoritative result.
- Reuse verified knowledge. Refresh dynamic facts only when movement, expiry, contradiction, state change or genuine uncertainty makes refresh necessary.
- Keep source verification distinct from the freshness of dynamic state. A verified historical mob record establishes the published catalogue fact; it does not establish current room occupancy. A verified mapped exit establishes captured topology; it does not prove a character has traversed it in the current session.
- Preserve source identity, provenance, exact identifiers and stronger evidence when reconciling records.
- Require tests that fail on the baseline defect, pass with the fix, and cover adjacent regressions. Record exact commands and results.
- Prefer fewer, clearer, faster decision paths; demonstrate caller/dependency coverage and behavior preservation before any consolidation.

**Do not:**
- Re-import, re-crawl or rediscover Cartobot data by default. First prove a specific missing or inaccessible source fact.
- Introduce a second authoritative database, external runtime importer, launch-time ingestion dependency, or a large new subsystem to bypass integration defects.
- Treat an absent relationship in one archive file as proof the relationship is absent from all captured sources; join using the verified VNUM/area/map records already in scope.
- Treat historical mob kill levels or win/flee/death counts as guaranteed live combat outcomes; keep their documented semantics.
- Replace stronger verified facts with weaker runtime observations, infer missing VNUMs/areas, or convert ambiguity into permission to act.
- Claim tests ran, a database was inspected, an agent reviewed, a command succeeded, or a live milestone was reached unless the corresponding evidence was actually obtained.
- Make production edits, alter the operational database, send live commands, merge or close PRs, or expand scope without the director's authorization.

### 23.6 Current audit baseline and findings carried forward

The latest source inspection in this audit continuation is pinned to **Squishums main `d852e1904bafbf303f6c3e5153c56badac11f49c`**. The coordination branch is a documentation branch and is not a substitute for that code baseline. The findings below are source-inspected, not locally executed or live-reproduced. No tests were run in this continuation; the operational `dod_master.db` was not available for direct inspection.

**Cartobot data-to-runtime findings:**
- **CB-01 / existing #088 — mob-to-area association gap:** the JSONL mob catalogue records do not themselves carry an area field; `repository_knowledge.py` currently initializes `guessed_areas=[]`. `world_intelligence.py::get_cartobot_area_intelligence()` filters area mobs using that field, so the catalogue records are omitted from area-specific results. This must be repaired by joining authoritative captured mob, room, VNUM and area sources where the relationship is actually established—not by guessing locations.
- **CB-02 — item statistics remain unstructured:** archive conversion stores `structured_stats={}` and preserves identification text as raw text; runtime item intelligence expects structured fields. Trace all captured item properties into item comparison/equipment selection.
- **CB-03 — item multi-location loss:** `repository_knowledge.py::_item_location()` retains only one location from a potentially multi-location source record. Quantify and preserve all valid source locations.
- **CB-04 — mob prior retrieval:** `KnowledgeRepository.get_mob_prior()` scans the full mob table and resolves by overly restrictive exact line/keyword matching; duplicate keywords can be ambiguous. Use indexed identity/alias resolution and return explicit ambiguity rather than a wrong mob.
- **CB-05 — room telemetry query cost:** `get_room_telemetry()` reads broad room/death/frontier records and filters requested VNUMs in Python. Verify indexes and replace unnecessary full scans with bounded VNUM queries, preserving results.
- **CB-06 — item source query cost:** `get_item_sources()` uses a leading-wildcard name match. Quantify usage and replace with indexed identity/alias retrieval where behavior can be preserved.
- **CB-07 — repository readiness is weak:** `KnowledgeRepository.available` and `get_status()` do not independently establish the completeness/integrity of all Cartobot tables, relationships and indexes. Readiness must reflect actual usable knowledge, not merely FTS/archive presence.
- **#088 / mob hunting use:** hunting ranking in `hunting.py::evaluate_mob_value()` uses encounter profiles, kill history and XP baselines; the inspected path did not directly consume Cartobot mob catalogue priors. Planner retrieval of a repository prior does not prove the hunting score uses it. Verify where source mob statistics should influence target ranking without confusing historical catalogue values with empirical character combat measurements.

**Room, VNUM and route findings:**
- **RM-01:** Cartobot rooms are incorporated into the unified adjacency representation, including virtual records for Cartobot-only rooms.
- **RM-02:** Cartobot exits are optional in unified routing and require the explicit Cartobot/unverified inclusion path.
- **RM-03 / CB-05:** room telemetry retrieval has broad table-scan behavior.
- **RM-04:** `resolve_room_for_vnum()` prefers local visited records but does not itself compare room title/area against the captured Cartobot identity and surface a conflict.
- **RM-05:** unexplored-frontier queries and `WorldMapper.explore()` use local `room_exits`, not the captured `cartobot_exits`; known distant Cartobot frontier leads are therefore not directly available to exploration selection.
- **RM-06:** Cartobot-assisted routing is not consistently used by all navigation callers. Verified-only routing may be intentional for emergency safety; the system must distinguish a known historical route awaiting verification from no known route, without silently allowing unsafe edges.
- **RM-07:** `mapper.py::sync_current_room()` does not directly compare the observed room identity against the captured Cartobot VNUM/title/area record; the inspected mapper path contains no direct Cartobot reconciliation call.
- **RM-08:** `sync_current_room()` defaults to `skip_if_known=False`; recovery paths may issue repeated looks. Determine which refreshes are justified by movement/desync/teleport and which repeat without a state change.

**Existing related findings:** reconcile rather than duplicate the existing #088 mob-catalogue-to-hunting finding and #089 planner recommendation-to-task-selection finding. Preserve CB/RM IDs and all existing INT/T/MECH/AUD IDs.

### 23.7 Explicit audit priorities — read-only until separately authorized

| Order | Priority | Workstream and deliverable | Current disposition |
|---|---|---|---|
| P0 | Critical safety | Reconcile stop-ship safety issues, especially #86 and AUD-001 mandatory healing reserve, AUD-002 room identity, AUD-006 variety-cycle safety/kill attribution. Verify current main/PR fixes and exact-head tests before any live progression. | Open audit; no new fix accepted in this continuation || P1 | Highest knowledge integration | Complete Cartobot room/VNUM/area/exit reconciliation: static identity, duplicate/collision handling, one-way/blocked exits, route eligibility, frontier use, current-room comparison and evidence-preserving mismatch handling. | RM-01–RM-08 source-inspected; DB/runtime tests not run |
| P2 | Mob catalogue and hunting | Join verified mob catalogue facts to captured area/room relationships; resolve duplicate keywords; make historical statistics available to hunting decisions with correct semantics; verify planner-to-task handoff. | CB-01/CB-04/#088 open |
| P3 | Items, drops, shops and equipment | Preserve all item stats and multiple locations; trace seller/source, price, mob drop and item VNUM to acquisition and class/stat-aware equipment choices. | CB-02/CB-03/CB-06 open || P4 | Other world services and progression | Trace captured quests, quest givers, trainers, healers, shops, banks, transports and passages into runtime selection and verified actions. | Not yet fully audited |
| P5 | Database integrity and performance | Verify actual built-in DB schema/rows/indexes/readiness, query plans, duplicate sources of truth, stale cache behavior and restart/migration persistence. | Operational DB unavailable to this audit; cannot certify |
| P6 | Architecture simplification | Map module/caller/dependency graph; identify redundant logic and expensive loops; propose only behavior-preserving consolidation with regression/performance evidence. | Deferred until P0–P5 paths are understood || P7 | Full class progression | Verify all 13 classes' level/unlock/MinPos/cost/target rules and class-specific combat/equipment progression through Level 100/remort. | Ongoing; exact mechanics must be source-backed |

This order controls audit attention, not implementation authorization. P0 safety must not be bypassed by progressing to later workstreams. Continue read-only research until the director explicitly authorizes a repair batch.
### 23.8 Immediate next audit assignment

**Work package AUDIT-CB-ITEMS-001 — ChatGPT, read-only audit.**
- **Objective:** continue from the mob/hunting audit into item statistics, acquisition sources and equipment/shop decisions.
- **Baseline:** Squishums `main@d852e1904bafbf303f6c3e5153c56badac11f49c`.
- **Inspect:** `repository_knowledge.py`, `knowledge_access.py`, `db.py`, `world_intelligence.py`, item/equipment/shop/hunting/planner consumers, Cartobot captured `items.jsonl` and related room/mob/map sources, plus focused tests.
- **In scope:** exact item identity/VNUM, all captured identification statistics, multiple locations, seller/source/price/drop relations, database representation, retrieval, class/stat-aware comparison, shopping/equipment decision and test coverage.
- **Out of scope:** re-import/re-crawl, production edits, schema changes, live shopping, unrelated feature work, and assigning Hydrogen/Claude without a separately recorded work package.
- **Deliverable:** source-to-runtime trace, stable finding IDs (reconcile CB-02/03/06), exact file/method references, missing/ignored/misparsed facts, test gaps and acceptance tests. State explicitly what could not be inspected or executed.
- **Reviewer:** Claude only if an actual independent review is requested and returned; no review is presumed.
- **Status:** ASSIGNED TO CHATGPT FOR READ-ONLY AUDIT; not implementation-authorized.

### 23.9 Change-control log

- **2027-01-01:** Added mandatory pre-work document reads, explicit AI ownership, ChatGPT's coordination-ledger accountability, work-package contract, evidence-based status vocabulary, binding Cartobot source policy, current CB/RM findings and ordered audit priorities. Documentation-only coordination update; no production code, tests, operational DB, credentials, live game or default branch changed.


## 24. Equipment damage ledger and cost-aware blacksmith scheduling

The director identified an additional gameplay requirement: equipment damage is reported during combat (for example, a message that an iron bracer is damaged). Squishums must turn those messages into persistent working state and make deliberate repair decisions rather than ignore the reports or immediately repair every minor item.

### 24.1 Required behavior
- Maintain a per-character, per-item/per-copy equipment-condition ledger. Parse each combat damage report and record item identity, copy/slot where available, resulting wear tag/condition, timestamp, source text and evidence confidence.
- Accumulate condition changes across fights and persist them across restarts. A damage report updates the working ledger; it must not be discarded when combat ends.
- Periodically reconcile the ledger with authoritative equipment/inventory inspection when stale, contradictory, materially damaged, before high-risk encounters, or when already planning a blacksmith visit. Do not spam checks every round or rediscover condition that remains current.
- Make repair decisions using condition severity, number/value/importance of affected items, expected repair price, current funds, blacksmith location/travel cost, safety and whether multiple repairs can be batched into one trip.
- Defer expensive repair of minor wear when safe and economically sensible, especially at low levels. However, severe wear or damage to critical equipment must trigger a safety threshold before high-risk fights; economy must never override combat safety.
- Verify repair using authoritative transaction output and a fresh condition check. Command dispatch, generic acknowledgement or assumed full restoration is not proof.

### 24.2 Evidence and unresolved Level-50s mechanic
The user reports a blacksmith exploit becoming available in approximately the Level 50s that changes repair economics. This is recorded as **USER-REPORTED, not independently verified**. Do not hardcode its unlock level, assume a discount, or automate its use until the exact mechanic, requirements, price effect and consequences are established from authoritative DoD help/source evidence and the director approves its use. Treat it as a future economic modifier, not as a reason to postpone ordinary repair safety.

The existing game-knowledge ledger now tracks this as **EQ-006**, adjacent to EQ-005's existing wear-tag and severe-wear safety rule. Existing legacy Cartobot-derived code/test references for `damaged_worn_items`, numbered dual-copy repairs and `repair_severe` are leads for audit only; they do not prove that current Squishums main has the complete persistent damage-event ledger or cost-aware batching behavior.

### 24.3 Acceptance tests required
1. Multiple damage reports across several fights update one persistent per-character ledger without losing earlier damage.
2. Similar item names and dual copies are tracked separately when the source identifies them; ambiguity remains explicit otherwise.
3. An authoritative inspection reconciles stale, replaced, removed or contradicted items without overwriting stronger evidence incorrectly.
4. Minor wear below the economic threshold can be deferred safely; severe wear on critical gear blocks or changes high-risk combat plans.
5. Multiple damaged items are batched when the expected combined repair is worthwhile.
6. Low-level repair cost/funds and travel opportunity cost influence scheduling; no unsupported assumption of free/cheap repair.
7. The reported Level-50s mechanic is not applied until its unlock and actual economics are source-verified and explicitly approved.
8. Failed/partial repair, insufficient funds, shop refusal and ambiguous acknowledgement do not mark items repaired; verify currency delta and refreshed condition.
9. Ledger state survives restart and remains character-scoped across remort/class changes.

### 24.4 Audit integration and priority
This requirement is part of the existing P3 item/equipment/shop audit, not a separate import project. Extend **AUDIT-CB-ITEMS-001** to trace combat damage parser events → item/copy identity → persistent DB ledger → equipment risk evaluation → repair scheduler → blacksmith route/transaction verification. Reconcile EQ-005 and EQ-006 with existing T-15, existing `damaged_worn_items`/dual-copy repair references, and any current implementation before creating new duplicate findings. Do not implement or alter the database without explicit authorization.

- **2027-01-01:** Added EQ-006 and the cost-aware equipment damage/repair requirements. Documentation-only update; no code, tests, operational DB or live game changed.


## 25. Shared AI task queue and active assignments

The authoritative numbered execution queue and current cross-agent work packages are maintained in:

- [AI Task Queue and Assignments — 2027-01-01](AI_TASK_QUEUE_AND_ASSIGNMENTS_2027-01-01.md)

The queue records the initial assignments for ChatGPT (COORD-003A coordination and P0 reconciliation), Claude (COORD-002 independent P0 audit), and Hydrogen (LIVE-025A evidence and integration return), followed by the sequential P0–P7 work packages and their dependencies, acceptance gates, and handoff rules.

These are assignments recorded in the shared repository. **Receipt or execution by any agent is not confirmed merely by this record.** Each agent must verify access, read the mandatory coordination documents, and report the exact refs and work-package ID. The project director retains final authority for production changes, database mutations, live gameplay, merges, and releases. The queue does not grant those permissions.

The existing P0–P7 order remains controlling. In particular, P0 safety work precedes P1/P2 integration and the existing P3 `AUDIT-CB-ITEMS-001`; that P3 task remains in the queue and includes EQ-006 equipment damage/repair requirements.

- **2027-01-01:** Added the shared AI task queue and linked it here. Documentation-only update; no production code, operational DB, credentials, or live game state changed.

## 26. COORD-003 — Independent LIVE-025 safety audit and workflow status (2027-01-01)

**Independent source report:** [COORD-003 LIVE-025 Safety Audit and Workflow Status](COORD-003_LIVE-025_SAFETY_AUDIT_AND_WORKFLOW_STATUS_2027-01-01.md). The report is based on Claude's user-uploaded `COORD-003 Independent LIVE-025 Safety Audit.md` and subsequent read-only GitHub workflow inspection.

### 26.1 Safety decision

**LIVE PROGRESSION IS NOT AUTHORIZED.** COORD-003 identifies F1–F8 as confirmed critical/high defects on audited main `fa24677f70c934ede110be7f32b473618bdb5490`, with F9–F10 and F11–F15 additional defects or integration gaps. The main branch has since advanced to `d852e1904bafbf303f6c3e5153c56badac11f49c`; its only additional commit is the scheduled CI workflow cadence update. No LIVE-025 safety repair was found in that main-branch delta. Hydrogen's reported completion is not equivalent to an integrated, independently accepted repair.

The safety register now explicitly includes:
- F1 global spam-warning stop is missing; the audited behavior is a timed lockout, not a persistent stop.
- F2–F4 failed/ambiguous escape and low/zero HP can allow unsafe continuation or false escape success.
- F5–F6 global command budgets and send-lock recheck are missing.
- F7–F8 low-HP override and unknown/stale max-HP fail-open behavior.
- F9–F10 emergency help lookup delay and fragmented warning detection.
- F11 reconnect can clear engine stop; F12 orchestrator stop can leave sender open.
- F13–F15 local cooldown misclassified as flee failure, stop during pre-send delay treated as success, and pager path bypasses the unified gate.

The exact incident command that caused the spam warning and the exact command sequence before zero HP remain unknown; do not infer them from the fake-transport reproductions.

### 26.2 Repair and release gates

R1–R7 and T1–T21 in the linked COORD-003 report are the controlling LIVE-025 repair specification and regression matrix. Before another live test, require: F1–F8/F11/F12 fixed with baseline-failing tests; all T1–T21 pass; static proof of one wire writer; incident replay halts with no attack after the threshold; 10,000-step randomized fake-server test respects budgets and never writes after halt; live workflows are manual-only with one shared concurrency group; independent review reproduces the evidence; and explicit project-director authorization for a short supervised live test.

### 26.3 Reprioritized work

- **P0 stop-ship:** latched wire-level stop; enforced survival state machine; confirmed escape; no attack fall-through; single writer and caller-independent budgets; stop persistence through reconnect/restart/orchestrator; pager/pre-send integration; live workflow containment.
- **P1 safety proof:** F/T regression coverage, incident replay, randomized 10,000-step test, single-writer static check, independent review.
- **P2 early progression defects:** healing reserve, verified room identity, truthful XP/quest attribution, practice/training guards, route/exit safety and recovery. Preserve existing finding IDs and PR ancestry.
- **P3+ deferred:** broader Cartobot parity, equipment/economy expansion, advanced class progression, remort and Level 100 until P0/P1 are accepted.

### 26.4 GitHub workflow status checked

- Current main is `d852e19`. Its workflow directory contains `ci-nightly.yml` and `capture-cartobot-map-screenshots.yml`; no live progression or live MUD workflow is present on main.
- CI workflow ID `476486255` is active. Scheduled main run `53175263509` completed successfully; Python regression and TypeScript/test/typecheck/build jobs both passed. This is offline CI evidence, not live safety evidence.
- Map screenshot workflow ID `472503418` is active and limited to two named archive branches or manual dispatch; it is not a gameplay workflow.
- Autonomous repair PR #85 is open and not merged. Three inspected workflow runs completed as jobs but skipped the Codex autonomous-repair step and downstream substantive-change/PR steps. The agent did not perform a repair in those runs.
- PR #67 remains open against `dawn-of-demise-world-knowledge`, not main. Its live progression and live smoke workflows include push triggers and use different concurrency groups (`squishums-single-live-game-session` and `dod-live-mud-test-character`). Do not merge it into that base in its current state. Inspected live runs `53084326457` and `53084884141` failed; they are not progression evidence.

### 26.5 Claude's next assignment

Claude is assigned **COORD-004 — Independent LIVE-025 repair-candidate and workflow safety verification**, recorded as A-04 in the shared task queue. Claude must locate and pin Hydrogen's exact candidate branch/PR/commit; compare F1–F8 and F11–F15 against current main and candidate; map T1–T21 to real tests and assess assertions; verify one-wire-writer and stop persistence across every transport/reconnect/restart path; inspect live workflow triggers/concurrency; and reconcile reported test claims against exact artifacts. If no candidate can be located, the correct result is BLOCKED. This is read-only: no code/PR/workflow/DB changes, no merges, and no live commands. Claude must not treat review of its own COORD-003 report as independent review.

**Status:** COORD-003 received and recorded; LIVE-025 not accepted; COORD-004 assigned but receipt/execution not confirmed; live progression prohibited pending acceptance and director authorization.

- **2027-01-01:** Added COORD-003 safety findings, workflow evidence, revised priorities, and Claude's COORD-004 assignment. Documentation-only coordination update; no production code, operational DB, credentials, live game or main-branch changes.

## 27. Immediate active batch — death, deity favor, corpse and item recovery (2027-01-01)

**Fresh main baseline pulled:** `d852e1904bafbf303f6c3e5153c56badac11f49c`. **Coordination task queue commit:** `fb3b54553d5938babcbffb0eb4a77f6cfa1c1257`. **Detailed report:** [RECOVERY-001 — Death, Favor, Corpse Retrieval and Live-Test Gates](RECOVERY-001_DEATH_FAVOR_CORPSE_AND_LIVE_TEST_GATES_2027-01-01.md).

### 27.1 New tasks opened
- **Claude COORD-005:** [Issue #88](https://github.com/dolphinesquidhunter-star/Squishums/issues/88) — read-only verification of DoD deity/favor/death/corpse supplication and item recovery mechanics, with mob/area/level pursuit/summon evidence. Issue opened; agent receipt/execution not confirmed.
- **ChatGPT RECOVERY-001:** [Issue #89](https://github.com/dolphinesquidhunter-star/Squishums/issues/89) — read-only source-path audit from death detection through corpse timer, halt/restart, route/supplication, complete item recovery and safe resumption. Started in this session.
- **Hydrogen:** continue existing LIVE-025 P0 repair task only. No overlapping corpse-recovery implementation while safety repairs remain open.

### 27.2 DoD mechanics now grounded in in-game help sweep
The existing 822-topic sweep in the Library contains:
- HELP FAVOR: favor ranges -2500 to +2500; it rises/falls with deity principles; high favor improves chance rolls/weapon bonuses; low favor penalizes; supplications spend variable amounts; alignment deviation can penalize favor.
- HELP FAVOR_LEVELS: Loved, Cherished, Honored, Praised, Favored, Respected, Liked, Tolerated, Ignored (0), Shunned, Disliked, Dishonored, Disowned, Abandoned, Despised, Hated, Damned (-2500). Intermediate numeric boundaries are not given in this help.
- HELP DEVOTE: `devote <deity>` / `devote none`; changing deities requires leaving the current deity first, sets favor to -1000 and causes temporary blindness.
- HELP SUPPLICATE: `supplicate corpse`, `supplicate object`, `supplicate recall`; corpse is moved to the character's feet; object creates deity sigil; recall returns to the normal recall point and bypasses norecall; costs vary. Deadly characters wait 10 ticks before corpse supplication.
- HELP DEITIES names DoD pantheon entries including Tecklai, Aer'isalia, Indadareth, etc. Deity-specific thresholds/benefits must be verified from DoD's own entries.
- HELP SUMMON documents a spell that summons another character, stuns the caster, and cannot summon a character who is fighting. It does not establish that a mob can summon the player after death.
- Full HELP REMAINS output, exact corpse decay time, and numeric supplication costs were not recovered in this pass; remain unknown until exact evidence is retrieved.

**Cross-game exclusion:** Dyrdex/Realms of Despair web pages are not DoD sources. Do not apply A'enari/Vl'aresch, numeric favor thresholds/costs, or their recommendations to DoD.

### 27.3 Runtime source map and initial findings
At fresh main `d852e19`:
- `brain.py` blob `2c2c9b78b07a153dca026ebb3b55f10333a71f9a`: death parser path emits death event and engages alert/kill switch.
- `survival.py` blob `fa4a2727a870b5355c5d303b05da590448321d34`: UTC corpse timer, recall/supplicate help lookup, route cost, hazard/no-supplicate checks, and supplicate-versus-route recovery.
- `orchestrator.py` blob `b6ecff142decebc3350557e126405af7f1628338`: corpse_recovery task branch and lost-corpse regear planning.
- `db.py` blob `514f0b9e89ec5066079beefc85b4627c4f10242e`: corpse recovery logs, death analyses and favor fields.
- `tests/test_survival.py` blob `d263da09aa3e0a3b236d0cb2807d8c9e5e8ab18b`: timer persistence and fake supplication path.
- `tests/test_brain.py` blob `2b7e4bb81509bf1901923253f2844ed88910d4c1`: death test asserts timer starts and death room becomes dangerous.
- `cartobot/dodbot.py` blob `8541cada8b89e65dbaec66ea52f5853435337a92`; `cartobot/README.md` blob `c77c5eba505336b0d877f67d42feffe5553c8562`: favor farming, mob/room quarantine, immediate retreat from pursuing mobs, and multipass corpse/coin recovery.

Initial source observation: Squishums' supplication path appears to issue one `get all corpse` and one `wear all` before clearing recovery, while Cartobot's precedent repeats loot/wear due the five-item inventory limit and separately verifies coins/items left. This is a concrete audit target, not yet a confirmed runtime defect. The full death-event → timer-start → orchestrator-resume path remains under trace; partial excerpts do not establish it is broken.

### 27.4 User-reported mob summoning hazard
The user reports that depending on character level, area and the mob that killed the character, mobs may summon the naked character back after death/area exit, causing repeated deaths; complex retrieval may require supplication. Retain as a high-priority hazard hypothesis. Cartobot documents pursuing/roaming mobs close behind after flee, but that does not independently prove post-death summoning. COORD-005 must identify specific mob/area/level/log/help evidence and distinguish summoning from pursuit or persistent aggro.

### 27.5 Live-test gate reaffirmed
Live testing cannot resume until COORD-003 P0 safety defects are repaired and independently accepted; T1–T21 pass with baseline-failing tests; randomized 10,000-step test and incident replay show no writes after halt; static single-writer proof exists; all required offline CI jobs pass on the pinned candidate; live workflows are manual-only with one shared concurrency group and dedicated test identity; recovery-specific tests cover favor/no-supplicate/deadly delay/multiple corpses/full inventory/coins/pursuers; and the user explicitly authorizes a supervised canary. The full ten-gate list is in RECOVERY-001.

**Status:** issues #88 and #89 opened; recovery research active; no code edits; no live commands; LIVE-025 remains stop-ship; no live test authorized.

- **2027-01-01:** Started a new read-only batch for DoD deity/favor/corpse mechanics and Squishums death-to-recovery runtime. Fresh main SHA and source blob SHAs recorded; shared task queue updated; report created.

## 28. RECOVERY-001 completed source-trace findings and RECOVERY-002 backlog
A deeper fresh source trace at main `d852e1904bafbf303f6c3e5153c56badac11f49c` found:
- Corpse timer start is in `dod_bot_pkg/combat.py` blob `9758c540b73b78a07403935f52ae961fe6727056`, triggered by prompt HP reaching zero or parsed death text. The handler also flags the death room dangerous and marks some Ankheg/Yigos cases supplicate-only.
- `dod_bot_pkg/integration.py` blob `4c145cb5f5f192a55cf8e08185348f5f6a92136d` clears hunt targets/buffs and records supervisor recovery state on death; it does not itself start the timer or schedule recovery. The bot's kill-switch halt and later orchestrator restart/resume path remains to be proven end-to-end.
- Own-corpse recovery in `survival.py` has a concrete completion-verification gap: supplication path ignores the `get all corpse` and `wear all` results, clears timer based on supplicate GateResult `ok`, and records recovered; route path checks only the first `get all corpse` outcome and clears timer when it is `ok`. Neither path verifies corpse-empty state or all items/coins recovered.
- `EquipmentManager.loot_corpse_multipass()` exists in `dod_bot_pkg/equipment.py` blob `c0be904216a4d7f8f35939b68f6eb2ecb39361f9`; it is used for ordinary post-kill mob loot when carry capacity is tight, not by the inspected own-corpse recovery path. Its suitability must be assessed before reuse.
- Existing `tests/test_survival.py` blob `d263da09aa3e0a3b236d0cb2807d8c9e5e8ab18b` covers a fake one-cloak corpse and timer persistence, but not multipass, full inventory, leftover items, coins, multiple corpses, deadly wait or verified corpse-empty completion.

**RECOVERY-002:** [Issue #90](https://github.com/dolphinesquidhunter-star/Squishums/issues/90) opened for Hydrogen, blocked until P0 LIVE-025 acceptance and explicit director authorization. Scope: multipass own-corpse retrieval, favor/no-deity/no-supplicate/deadly 10-tick handling, coin/container recovery, multiple corpses, and only clear timer after server-confirmed complete retrieval. This is queued, not started implementation.

**Current active batch:** Claude COORD-005 issue #88 (receipt/execution not confirmed); ChatGPT RECOVERY-001 issue #89 (source trace completed for initial findings; further end-to-end path verification remains); Hydrogen LIVE-025 P0 continues; Hydrogen RECOVERY-002 issue #90 is blocked on P0.

Detailed source trace and acceptance criteria are in [RECOVERY-001 report](RECOVERY-001_DEATH_FAVOR_CORPSE_AND_LIVE_TEST_GATES_2027-01-01.md). No code edits, DB changes, live commands or merges were made.

- **2027-01-01:** Added verified corpse-recovery completion gap and queued RECOVERY-002 after P0.

## 29. RECOVERY-001 death-to-restart trace — 2027-01-01
Fresh main still `d852e1904bafbf303f6c3e5153c56badac11f49c`. Confirmed static flow: combat prompt HP<=0 starts 900-second UTC corpse timer and saves death room; brain death handler emits death then engages kill switch; integration clears hunt target/buffs and records recovering; planner returns corpse_recovery first while timer active and not backed off; orchestrator dispatches SurvivalPlanner.recover_corpse; explicit operator start clears kill switch and resets supervisor. This means a deliberate operator restart should lead to corpse recovery first, but no end-to-end test currently proves that sequence. Do not auto-restart after death.
**Outstanding confirmed defect:** corpse timer is cleared based on supplicate/get command GateResult `ok`, not proof of corpse-empty state or complete inventory retrieval. Existing test only exercises a one-cloak corpse. See RECOVERY-001 report section 10 and issue #89 comment.
**Next acceptance test:** fake runtime death → halt → assert no wire writes → explicit operator restart → assert first planned task is corpse_recovery and no unrelated action → simulate partial loot / full inventory → assert timer remains active until verified complete. Keep recovery code blocked on P0 LIVE-025 acceptance.


## 30. Latest coordination CI and agent receipt status — 2027-01-01
- PR #87 remains open on coordination branch; latest head `f14726fc218f29754dbfba57470d706848c67ec5`, base main. No merge.
- Latest PR CI run [53183946072](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/53183946072) was queued at poll; Python unit/regression job had started and TypeScript/typecheck/build remained queued. Not yet green.
- Earlier PR runs after rapid successive documentation commits were cancelled by newer runs; do not count them as success.
- Main scheduled CI run `53175263509` passed at main `d852e19`; it is not proof for latest coordination head or a LIVE-025 candidate.
- Claude COORD-005 issue #88 has no response/comment; agent execution not confirmed. ChatGPT RECOVERY-001 #89 has a progress comment; source audit continues. Hydrogen RECOVERY-002 #90 is blocked on P0.
