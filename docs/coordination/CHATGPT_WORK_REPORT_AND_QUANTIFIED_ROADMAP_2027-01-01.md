# Squishums — Work Report, Quantified Roadmap and Forecast
**Reporting date:** 2027-01-01  
**Repository:** `dolphinesquidhunter-star/Squishums`  
**Coordination branch:** `coordination/master-operating-record-20270101`  
**Purpose:** Record the workstreams, intended outcomes, measurable progress, throughput limitations, and effort forecast.  
**Evidence rule:** Repository artifacts and code paths fetched during this session are verified at their stated refs; prior agent reports remain report-derived unless independently checked. This is not a production acceptance or gameplay success report.

## 1. Executive assessment
The project has a substantial body of code, imported game knowledge, offline tests and planning documents, but the controlling outcome remains unproven: autonomous server-confirmed progression from Level 1 through Level 100, remort, then Class 2 Level 100. The current critical-path measure is not code volume or test count. It is the number of consecutive, independently verified gameplay milestones completed without unsafe behavior or false success.
**Current verified live-gameplay acceptance:**
- Accepted autonomous kills: 0 in the evidence reviewed for this report.
- Accepted kill-attributed XP gains: 0.
- Accepted level-ups beyond the reported Level 2 baseline: 0.
- Accepted Level 1–20 autonomous progression runs: 0.
- Accepted Level 100 / remort / Class 2 Level 100 milestones: 0.
These are evidence counts, not claims that no prior attempts or code exist.
## 2. Workstreams, owners, intended outcomes and measures
| Workstream | Accountable owner | What it must accomplish | Completion measure |
|---|---|---|---|
| Project coordination / evidence ledger | ChatGPT | Maintain stable IDs, current branch/PR/commit facts, dependencies, acceptance gates and decisions | Every material issue has owner, reviewer, evidence, status and acceptance test |
| Game mechanics / parsers / knowledge integration | Hydrogen | Convert actual DoD help/SLIST/log rules into correct parsed facts consumed by runtime decisions | Source → parser → DB → consumer → legal command → server response trace passes for each critical mechanic |
| Independent audit / adversarial review | Claude | Independently challenge mechanics, code paths, tests, branch diffs and gameplay evidence | Each material finding has AGREE / DISAGREE / PARTIAL disposition with reproduction or counterexample |
| Runtime / MUD connection integration | Hydrogen (implementation); ChatGPT (boundary discovery/reconciliation); Claude (review) | Correctly connect Squishums to the actual MUD connection/runtime repository and bridge | Identified repo + exact SHA + documented interface + authenticated isolated session + tested stop/recovery |
| Navigation / map / room identity | Hydrogen | Build reliable room identity and safe, verified routing | No route or combat action proceeds on unknown/stale room identity; path edges are server-verified |
| Survival / healing / supplies | Hydrogen | Prevent optional tasks and combat when survival prerequisites are unmet | Mandatory survival gates are terminal; reserve/restock failure results in safe recovery or stop |
| Hunting / target safety | Hydrogen | Select only present, identified, safe targets in valid rooms | Fresh presence + target identity + room safety + consider evidence before engagement |
| Combat / outcome attribution | Hydrogen | Use CommandGate and class-legal combat; attribute only target-specific kills and XP | Server death, target disappearance, XP and fresh score reconcile to one encounter |
| Shops / equipment / economy | Hydrogen | Discover services, transact correctly, reconcile inventory/currency and legal equipment | Buy/sell/repair/equip requires transaction and post-state proof; layered gear rules preserved |
| Quests / trainers / progression | Hydrogen | Correctly identify quest/trainer state and synchronize practice, XP and levels | No speculative training; quest rewards and level changes verified by fresh authoritative state |
| Tests / release | Hydrogen | Add isolated regressions and reliable CI/test evidence | Pinned SHA, exact commands, clean environment, complete output, independent review |
| Live acceptance | Hydrogen operates only when authorized; Claude audits; ChatGPT integrates | Prove safe bounded live gameplay and progression | Stage 0 passes, then one kill → XP → level-up → repeated early progression with immutable logs |
## 3. Work completed and independently checked in the current coordination cycle
1. Created and linked the master coordination record, AI responsibility charter, Hydrogen mechanics report, ChatGPT static audit and daily progress record on the coordination branch.
2. Defined system-by-system role ownership and boundaries: Hydrogen implements; Claude independently audits; ChatGPT reconciles and evaluates acceptance; project director authorizes scope, production changes, merge and live play.
3. Opened PR #68 to replace old Cartobot source with the exact Cartobot (3) archive, remove stale source copies and make importer resolution strict. Current GitHub issue/PR metadata confirms PR #68 remains open; its body states tests are pending. It is not merged.
4. Fetched the master record, AI charter and independent audit back from GitHub during this session. The master record contains 17 numbered sections before this report is appended.
5. Refreshed PR #68 metadata and comments: it remains open; no PR comments or test results are present in the returned issue-comment list.
6. Revisited relevant main-branch code paths. The combat source inspected in this cycle confirms:
   - `should_flee()` computes no HP percentage when max HP is unknown and has no explicit unknown-max-HP branch before returning no flee, unless another independent condition triggers. The existing test expectation is therefore a deliberate policy gap requiring director decision, not an accidental inference.
   - `run_variety_cycle()` sends direct `kill` commands for candidate names, counts broad combat/XP/death text as success, and does not itself perform current-room presence, fresh consider, normal target acquisition, or target-specific death/XP correlation. This independently supports AUD-006 at the inspected source.
   - `validate_target_safety()` checks no-combat room only when an effective room key exists; missing room identity therefore bypasses that specific room restriction check. This independently supports the relevant portion of AUD-002.
7. The Cartobot (3) migration remains gated on Hydrogen's focused importer tests and Claude's independent review. No claim is made that those tests have passed.
## 4. Audit inventory and measurable defect backlog
The ChatGPT static audit contains 12 stable AUD findings:
- **3 Critical:** AUD-001 healing-reserve fall-through; AUD-002 missing-room fail-open; AUD-006 variety-cycle bypass / false kill attribution.
- **8 High:** AUD-003 inconsistent room safety; AUD-004 crowd classification; AUD-005 stale mob presence; AUD-007 broad consider identity; AUD-008 coarse area-level suppression; AUD-009 unknown practice points; AUD-010 unknown-HP policy; AUD-011 ordinary pre-combat buffs.
- **1 Medium:** AUD-012 room occupancy freshness model.
The original INT-01–INT-12, T-01–T-32 and MECH-01–MECH-21 identifiers must be preserved. AUD identifiers cross-reference and do not replace them.
**Critical-path order:** (1) mandatory survival gate; (2) room identity fail-closed; (3) shared room safety; (4) disable/rewrite unsafe variety cycle; (5) correct hostile crowd classification; (6) strict target/consider identity; (7) room-level candidate evaluation; (8) practice-point certainty; (9) occupancy freshness; (10) unknown-HP policy decision; (11) legal ordinary buff preparation.
No implementation batch should begin until Claude's independent audit is reconciled and the director approves the specific files/issues. This prevents overlapping edits and preserves the existing ownership agreement.
## 5. Current blockers and dependencies
1. **Claude COORD-002:** no actual report was available in this session; independent audit remains pending.
2. **Separate MUD connection repository:** the director has confirmed it exists, but its exact GitHub URL/name is not identified in the shared record. This must be supplied or discovered from verified references; do not guess or duplicate it.
3. **PR #68:** focused tests and independent review pending; not merged.
4. **Stage 0:** previously reported 2/6 checks passed (4 failed). Re-run in a clean scratch environment with DB backup, complete character state, raw logs, command/decision trace, kill switch, isolated credentials and verified bridge.
5. **Live evidence:** no accepted kill/XP/level-up proof in the evidence currently reviewed.
6. **Baseline freshness:** the static audit is pinned to main commit `4385d0ddcbd5dd34f79ee9a22b623421216fe49a`; refresh main and all relevant PR heads before assigning fixes. Do not assume that the audit SHA is current HEAD.
7. **Cartobot comparison:** only the exact Cartobot (3) archive is authoritative. Do not use old extracted sources or older archives as a behavioral comparator.
## 6. Quantifiable rate of progress
A trustworthy historical velocity cannot yet be calculated. We do not have a complete dated ledger of work-start/work-finish, verified defect closures, review latency, test runs and accepted gameplay milestones. Repository commit counts and reported test totals are not a valid substitute for throughput.
**Verified output in this coordination cycle:**
- 5 core coordination/audit artifacts linked in the shared record (master, role charter, mechanics audit, ChatGPT audit, daily report), plus this report.
- 1 Cartobot source replacement PR open, not merged.
- 12 static audit findings recorded (3 critical, 8 high, 1 medium).
- 0 audit findings accepted as fixed in this cycle.
- 0 new offline test runs executed by ChatGPT in this cycle.
- 0 live commands issued by ChatGPT; 0 live gameplay milestones accepted.
This means the measurable rate for *documentation and audit inventory* is positive, while the rate of verified production defect closure and live progression in this cycle is **0 accepted fixes / 0 accepted gameplay milestones**. That is the honest rate; it must not be dressed up as a percentage complete.
**Required velocity dashboard going forward (update each session):**
- Issues closed with independent acceptance / week.
- Critical/high defects open vs accepted.
- Regression tests added and passing on pinned SHAs.
- Stage 0 checks passed / 6.
- Live commands with complete pre-state/response/post-state evidence.
- Server-confirmed kills, target-specific XP awards, level-ups and deaths.
- Highest consecutive verified level reached.
- Review turnaround time and blocked days by dependency.
## 7. Effort forecast — ranges, not a promised calendar
These are planning estimates for focused engineering/review effort, not measured velocity. They assume one primary engineer, Claude review, access to a reproducible test environment, and no major redesign or long external runtime outage.
| Phase | Work included | Estimated focused effort | Exit criterion |
|---|---|---:|---|
| A. Baseline and audit reconciliation | Refresh branch/PR state, receive Claude report, reconcile INT/T/MECH/AUD, identify connection repo | 2–5 person-days | One pinned baseline and approved issue/file ownership |
| B. First safety/correctness repairs | AUD-001/002/003/006 and linked INT/T items; reproductions, tests, independent review | 5–12 person-days | Critical safety paths pass adversarial tests; no false kill success |
| C. Early-game blockers | AUD-004/007/008/009/005/012, score sync, navigation/exit graph, supply/shop/trainer paths | 8–18 person-days | Repeatable safe Level 1–20 loop in isolated runtime |
| D. Bridge and Stage 0 | Identify separate repo, integration contract, credentials isolation, backup/log/kill switch, preflight | 3–8 person-days after access is available | 6/6 preflight checks pass; safe stop demonstrated |
| E. First live acceptance | Bounded live kill, XP attribution, score refresh, level-up; diagnose and repeat | 3–10+ person-days | One accepted kill → XP → level-up sequence |
| F. Sustained early progression | Repeated progression, healing, supplies, loot, travel, training, recovery, death handling | 10–25+ person-days | Multiple sessions and checkpoints through Level 20 with no unresolved critical safety defect |
| G. Level 21–100, remort and Class 2 | Mid/late-game areas, quests, skill/class restrictions, gear/economy, remort, second-class leveling | Not responsibly estimable yet | Requires measured XP/level rates, server mechanics, session reliability and remort rules |
The focused effort for phases A–F is approximately **31–78+ person-days**, excluding wait time for the user, access, external agent availability, server uptime, and major unknowns. This is a broad engineering range, not a delivery date. It is not valid to extrapolate a calendar completion date from the current documentation rate.
**Why Level 100 cannot yet be forecast:** we have no accepted XP/hour baseline, level-by-level XP curve validated against this character/class, kill rate, death/recovery rate, uptime, remort constraints or second-class progression measurements. Any numeric end-to-end estimate would be fabricated. After a stable Level 1–20 run, collect XP/hour and XP required per level for several sessions; then forecast Level 21–100 using observed rates and confidence bands.
## 8. What success should look like, numerically
The following are proposed reporting gates, not assertions that the bot currently meets them:
1. 100% of new combat starts require known room identity, safe-room validation, fresh target presence and identity, and a current safety/consider result.
2. 100% of mandatory survival failures prevent optional hunting/training.
3. 100% of accepted kills require target-specific death evidence plus target disappearance or equivalent server state; XP must be tied to that encounter.
4. 100% of level-up claims require a fresh authoritative score showing the new level.
5. Stage 0 must pass 6/6 before any live progression.
6. First early-game acceptance: at least 10 consecutive verified kill/XP cycles across at least two controlled sessions, with zero unresolved critical safety violations; include healing/restock/travel recovery cases.
7. Level checkpoints: 10, 25, 50, 75, 80, 90 and 100; at each checkpoint retain score, skills, equipment, inventory, currency, location, raw log and decision trace.
8. Remort and Class 2 Level 100 require separate server-confirmed state and skill/equipment restoration checks.
These gates should be adjusted only through explicit director decision and evidence.
## 9. Next tasks in execution order
1. ChatGPT: append this report to the master record and keep the issue/evidence ledger current.
2. ChatGPT: continue static audit beyond AUD-001, focusing on all command paths, CommandGate enforcement, target acquisition, kill/XP attribution, state refresh and navigation.
3. Claude: deliver COORD-002 and challenge AUD-001..012 independently.
4. Hydrogen: run focused Cartobot importer tests on PR #68 exact head SHA; report command, full output and SHA. Claude reviews the same SHA.
5. Project director: provide the separate MUD connection repository URL/name when convenient, or authorize discovery from a named verified reference.
6. After reconciliation: obtain director approval for a narrowly scoped first repair batch; Hydrogen implements, Claude reviews, ChatGPT verifies.
7. Hydrogen: pass Stage 0 6/6 in scratch; Claude audits evidence; ChatGPT gives go/no-go recommendation; director authorizes live session.
8. First live proof: one safe kill, target-specific death, XP, fresh score and level-up; then build repeatability.
## 10. Forecast update rule
Recalculate the effort and schedule only after recording actual focused effort and cycle time for at least three completed repair/review/test batches and two controlled live sessions. Until then, report ranges and blockers, not a false precision date.
## 11. Limitations
This report does not claim that Claude's report was received, that Hydrogen ran PR #68 tests, that any AUD finding is repaired, that Stage 0 passed, that the separate connection repository was identified, or that any live gameplay milestone was achieved. It does not authorize production changes, merging, or live commands.

## 12. Continued independent source inspection — supplemental findings
**Inspection ref:** Squishums `main`; exact blob hashes below. This supplements, and does not replace, the pinned audit report. The repository's current main HEAD was not independently pinned during this incremental inspection, so findings must be rechecked against the refreshed baseline before implementation.
- `dod_bot_pkg/planner.py`, blob `1cc546156ef8862fe89ad826c144d306cd4804d1`: the healing-restock branch returns a restock task only when a restock plan exists; otherwise it checks a limited list of vital-deficit reason prefixes. A mandatory `no_heal_reserve` reason is not in that list. The code then continues into dualclass/training selection. This confirms the AUD-001 / INT-06 fall-through path at source level.
- `dod_bot_pkg/planner.py`, same blob: training selection condition is `practice_points is None or practice_points > 0`; unknown balance is therefore eligible to schedule training. This confirms AUD-009 / INT-07.
- `dod_bot_pkg/hunting.py`, blob `3427660182948267c2f2c14d36109ed669f8d1ec`: `_mobs_in_current_room()` merges fresh LOOK presence with the persisted `mobs_seen_json` room list without an occupancy-age check; target-room candidate generation promotes persisted room mob names to `confirmed_present` with `live_room_seen=True`. The stored room list is not proven to be a current observation. This confirms the AUD-005/AUD-012 stale-occupancy concern.
- `dod_bot_pkg/hunting.py`, same blob: `_consider_reply_matches_mob()` accepts any one shared non-stopword token and returns true for generic subjectless consider text. This confirms AUD-007.
- `dod_bot_pkg/hunting.py`, same blob: crowd count uses all deduplicated presence names; when at least five are present, it blocks only if HP fraction is below 80%; unknown HP fraction defaults to 1.0. This confirms the behavior described by AUD-004. Mob aggro/high-level classification is a separate pass and does not first classify every presence entry as hostile.
- `dod_bot_pkg/command_gate.py`, blob `279011511ca6ef8fb0a9af6fa9eaf5b1e87e3a29`: `send()` checks kill switch, global spam lockout, blocked-exit policy, cooldown, same-command repeat count and redundancy before dispatching via the gate's `_transport_send`; it logs outcomes and applies failure phrase handling after dispatch. This supports the intended central gate contract. A repository-wide proof that every live transport call is exclusively routed through this gate is still outstanding; targeted GitHub code-search queries returned no useful matching excerpts and are not treated as proof of absence or exclusivity.
- `dod_bot_pkg/combat.py`, blob `9758c540b73b78a07403935f52ae961fe6727056`: the earlier AUD-002/AUD-006 confirmations remain as stated in Section 3 and the pinned audit.
**Result of this incremental audit:** five existing AUD findings have additional direct source support (AUD-001, AUD-004, AUD-005, AUD-007, AUD-009), and the positive CommandGate protections have been inspected. No new stable AUD ID is created in this pass; no tests were executed; no fixes were made.

## 13. Authoritative help-corpus review and correction: practice points
**User correction accepted:** the game provides a direct, read-only way to query practice-point balance. Squishums has no valid reason to treat the balance as inherently unknowable. The prior wording of AUD-009 described a code defect but did not sufficiently account for the authoritative game command or distinguish a game limitation from a synchronization failure.
### 13.1 Help evidence read
Read the complete Library file `egg (1).txt` (965,667 bytes; 17,082 lines), including all sequential chunks and the explicit `ALL 822 HELP FILES COMPLETED` marker at line 17081. The sweep records requests 1/822 through 822/822, including the complete `HELP PRACTICE` response at request 580/822. Also read `GPTR.txt` (242 lines), which contains `HELP SKILLS`, `HELP SLIST`, and `HELP PRACTICE`, and inspected the runtime transcript `2026-12-05#19-35-30.txt` for actual `PRACTICE` output and balances.
Authoritative rules from `HELP PRACTICE` in `GPTR.txt` lines 160–181 and `egg (1).txt` lines 12961–12982:
- `PRACTICE` without an argument returns current ability levels in skills and spells and can be checked anywhere.
- `PRACTICE SHOW <ALL/SPELLS/SKILLS/WEAPONS/TONGUES>` displays the selected category.
- `PRACTICE <skill>` is the spending/training operation; that operation requires a guild master.
- Unused practice sessions are saved. Wisdom at level gain determines sessions awarded.
`HELP SKILLS` says `practice` displays currently available skills and their practiced extent; `SLIST` gives the class unlock list and maximum practice level (`GPTR.txt` lines 129–149). The runtime transcript records actual balance lines including `You have 3 practice sessions left.` and `You have 0 practice sessions left.` (`2026-12-05#19-35-30.txt`, lines 1700 and 751 respectively).
### 13.2 Code-path trace and root cause
Source inspection on Squishums `main` (file blob SHAs below):
- `dod_bot_pkg/skills.py`, blob `1addbdfc030bc077ce6e703172e6f11411ec5a4d`: `PRACTICE_LEFT_RE` explicitly parses the `You have N practice sessions left` form. `parse_practice_output()` stores the count when found. `sync_practice_status()` issues the bare `practice` command, but declares the sync successful when **either** skill rows **or** practice-point count parsed. It does not require the count to be present or reject a partial practice response.
- Same `skills.py` blob: `train_unlocked_skills()` initially trusts cached `practice_points`; if the value is `None`, it continues through candidate/trainer selection. At the trainer it issues bare `practice`, but catches `FailedActionError` and continues. It does not require the query to have returned a parsed, authoritative count before entering the `practice <skill>` spending loop. The loop only stops on known `<= 0`; `None` is not a stop condition.
- `dod_bot_pkg/planner.py`, blob `1cc546156ef8862fe89ad826c144d306cd4804d1`: training is scheduled when `practice_points is None or > 0`. This turns an application telemetry gap into permission to attempt training.
- `dod_bot_pkg/brain.py`, blob `2c2c9b78b07a153dca026ebb3b55f10333a71f9a`: startup and reconnect both call `sync_practice_status(force=True)`, but startup ignores the returned sync status; reconnect reports it but does not itself establish a hard execution gate for training.
- `dod_bot_pkg/skills.py`, same blob: level-up handling deliberately writes `practice_points = NULL` when the old cached count is zero or falsey, on the assumption that level-up grants new sessions. It then immediately invokes training. The authoritative `practice` command should be used to read the actual post-level-up count rather than manufacturing an unknown state.
- `tests/test_skills.py`, blob `7970a1b8ad4b63cbc27fff35aaece081a24d36ce`: existing tests demonstrate the happy path where bare `practice` returns a count, including the level-up refresh case. They do not cover failed, truncated or partial practice queries, missing count with parsed skill rows, or prove that `None` blocks every spending path.
### 13.3 Correct interpretation and required repair
`practice_points=None` means **Squishums has not successfully synchronized the balance**; it does not mean the game balance is unknowable and must never be treated as evidence that points may exist.
Required behavior:
1. Bare `practice` is a read-only authoritative state query and is available anywhere; run it during startup, reconnect, after every level-up, and immediately before any practice-spending batch.
2. Require an explicit parsed session count before marking practice sync complete. A partial response containing skill percentages but no count is incomplete for this purpose. Record freshness, character/class identity, timestamp and raw response evidence.
3. If query fails, times out, is truncated, or its count cannot be parsed, retry/refresh through the same CommandGate and stop the training action. Do not travel to a trainer merely to discover the balance; trainer travel is only relevant to spending.
4. Planner may schedule skill practice only when the balance is fresh and explicitly greater than zero. A zero balance means no practice spending. An unknown/stale balance means synchronize, not train.
5. Immediately after `practice <skill>`, refresh with bare `practice` (or require a fully parsed server count line from the spending response) before another spending action. Never decrement a cached guess when the server count is available.
6. On level-up, do not clear a known zero to `NULL` and then proceed. Query `practice` and persist the exact server-returned balance; if the query is incomplete, hold training until refreshed.
7. Add tests for: query available outside guild; count zero; count positive; missing count with valid skill rows; partial/truncated output; query transport failure; reconnect sync failure; level-up sync; and proof that `None` causes zero `practice <skill>` commands.
**Disposition:** AUD-009 remains High, but its root-cause description is refined: the issue is not an absence of a game-side source of truth. The issue is failure to require a complete bare-`practice` synchronization before training, combined with planner `None`-as-eligible semantics and level-up's deliberate nulling. This is a concrete fix target; no code has been changed and no tests were run in this review.

### 13.4 Corpus completeness distinctions
The 822/822 sweep is a completed request sequence, not 822 distinct readable help bodies. The repository ingestion manifest `squishums-repository-ingestion-ci.json` reports 822 HLIST entries, 817 distinct/dispositioned topics, 5 duplicate entries, 814 captured bodies, 1 immortal-only, 1 pending and 1 refused; 2 entries remain unresolved in the manifest. Its importer processed 816 topics and extracted 832 claims, with 2,426 unparsed segments retained. Thus the sweep is complete as a capture run, but access/disposition and semantic extraction are separate measures.
The same manifest records a separate historical SLIST capture `2026-12-20#23-05-18.txt`: 13 classes and 1,394 skill rows. That is distinct from the 822 help-topic sweep. `GPTR2.txt` was also read in full (415 lines) and contains a Cleric character's current PRACTICE balance of 1 and a detailed class SLIST through Level 100 with Current/Max/MinPos. These captures are historical, not current live verification. Do not describe the 822 help file sweep as containing every class's SLIST output.

## 14. Persistent working game-knowledge ledger established
Created `project_knowledge/DOD_GAME_KNOWLEDGE_LEDGER.md` and made it a mandatory pre-read in `project_knowledge/README.md` and `docs/coordination/AI_RESPONSIBILITIES_AND_CHATGPT_NEXT_STEPS.md`. The master coordination record links the policy. The ledger is structured around stable mechanic IDs, evidence provenance/confidence, original source register, implementation implications, open questions and a mandatory refresh checklist.
Initial domains seeded: command/query semantics; practice-point synchronization; character attributes; class/current-character SLIST distinction; MinPos and fighting styles; spell use; combat/room/target safety; survival, food and recovery; consumable safety; economy; layered/enchantable equipment; shops; traps; progression/remort. User-confirmed rules remain distinct from help-documented, SLIST-documented, historical live-log, offline-verified and inferred claims.
Also appended the bare-practice evidence-to-code trace to `project_knowledge/KNOWLEDGE_INTEGRATION_LEDGER.md`. This turns the practice-point issue into a cross-referenceable mechanic record (`CMD-001`–`CMD-004`, `AUD-009`) rather than an isolated audit observation.
**Operating commitment:** At the start of each future gameplay audit session, read the working ledger and relevant domain/traceability notes, refresh the original source passages relevant to that code path, then update the ledger before closing the session. This is a process requirement, not a claim that all game mechanics have now been exhaustively reviewed.
