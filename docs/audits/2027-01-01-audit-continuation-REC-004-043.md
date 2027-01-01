# Squishums / Dawn of Demise — Audit Continuation Ledger (REC-004–REC-043)

**Prepared:** 2027-01-01  
**Repository:** `dolphinesquidhunter-star/Squishums`  
**Audit branch:** `work/cartobot-fast-track-2027-01-01`  
**Authority:** Use only the user's latest Cartobot source instance, Cartobot (3), as the comparative source.  
**Purpose:** Preserve the continuation findings from the Jan 1 target-by-target audit. This is an addendum to the existing Library master `Squishums_FULL_Engineering_Audit_Report.txt`, not a replacement for its historical findings. The older master has its own numbered ledger; REC IDs below are the separate continuation namespace used in the Jan 1 conversation. Do not merge or renumber without an explicit crosswalk.

## Evidence and verification rules

- Findings below are source-inspection results against feature branch `work/cartobot-fast-track-2027-01-01`, unless explicitly labelled otherwise.
- Source presence does not prove live MUD behavior. Live progression is not verified; credentials and the local Mudlet runtime are unavailable in this audit environment.
- No tests were executed for the findings in this continuation. Test cases listed are requirements, not claimed results.
- No code changes are authorized by this audit log. The only repository changes in the current work are the audit documentation and the previously recorded mapper parser correction.
- Preserve CommandGate as the sole command execution path. Keep production DB, logs, credentials, and `main` untouched.

## REC-004–REC-039 — Prior continuation findings retained

| ID | Status | Finding / required investigation |
|---|---|---|
| REC-004 | PRESENT | Corpse recovery lacks timestamped occupant evidence, per-mob aggression, and wandering-mob evidence. |
| REC-005 | PRESENT | Supplication can clear the corpse timer without verified loot; path/command outcome is treated as loot success without inventory confirmation. |
| REC-006 | PRESENT | Equipment parser can retain stale slots; inventory snapshots lack freshness guarantees. |
| REC-007 | PRESENT | Persisted regear plan is not consumed as an executable recovery job. |
| REC-008 | PRESENT | Retry cooldown is transient; attempts, phases, and resumable progress are not durably tracked. |
| REC-009 | PRESENT | Recovery route assumes selected recall origin without verifying actual current position. |
| REC-010 | PRESENT | Corpse state is singleton and death handlers are inconsistent. |
| REC-011 | PARTIALLY ADDRESSED | Reconnect sync exists, but orchestrator does not reliably resume automatically; failed room sync is not consistently a startup blocker. |
| REC-012 | PRESENT | Recovery deadline checked only at start; estimated route cost is not used to determine deadline viability. |
| REC-013 | PRESENT | Persisted hazard flags are ignored by recalculated recovery hazard checks. |
| REC-014 | PRESENT | Recovery is prioritized before ordinary combat but lacks a fresh safety preflight. |
| REC-015 | PRESENT | Mapper can report an expected destination as current without independent confirmation; recovery may count it as a completed route step. |
| REC-016 | PRESENT | No fresh threat check at corpse room after movement. |
| REC-017 | PRESENT | Dangerous route fallback may be selected when no safe route exists. |
| REC-018 | PRESENT | Recall command result is ignored; destination room is not verified before routing onward. |
| REC-019 | PRESENT | Danger flags can persist and mix historical, current, and permanent hazard evidence. |
| REC-020 | PRESENT | Corpse-run estimate uses fixed three seconds per step and is incomplete; user-supplied starting estimate is approximately one second per room. |
| REC-021 | PRESENT | Recall-point selector may choose synthetic distance-zero candidate without validating route. |
| REC-022 | PRESENT | No global aggregate command-burst limiter; identical-command throttling can be evaded by alternating commands. |
| REC-023 | PRESENT | No-mapper recovery accepts command `ok` without destination verification. |
| REC-024 | PRESENT | Recovery can proceed with missing/inactive/malformed corpse timer; help discovery may occur before timer validation. |
| REC-025 | PRESENT | Orchestrator substitutes current room for missing death-room target. |
| REC-026 | PRESENT | Death events do not call `start_corpse_timer()`, so active recovery state may never be created. |
| REC-027 | PRESENT | Recovery backoff suppresses the highest-priority recovery task and planner resumes ordinary activity. |
| REC-028 | PRESENT | Transient failed recovery can trigger a lost-corpse regear plan; no actual plan consumer was found. |
| REC-029 | PRESENT | Corpse timer can be persisted without valid death-room identity. |
| REC-030 | REFINED | Earlier broad claim was overstated: `loot_corpse_multipass()` exists. Actual gap is incomplete capacity recovery. |
| REC-031 | PRESENT | Corpse sacrifice protection receives incomplete safety context; orchestrator omits `has_unlooted_items` and `body_part_pending`. |
| REC-032 | PRESENT | Quest-item and cooking-source protection heuristics have coverage gaps. |
| REC-033 | PRESENT | Item protection matches name/keyword; stored `item_key` is ignored by resolver. |
| REC-034 | PRESENT | General quest/unique-item protection is not populated as durable policy. |
| REC-035 | PRESENT | Full-loot bookkeeping collapses duplicate item names. |
| REC-036 | HIGH | Multipass corpse retrieval does not stow/free capacity and resume; Cartobot (3) iterative loop does. |
| REC-037 | HIGH | Orchestrator invokes multipass only when `can_carry_more()` is false; method's own threshold is >=3, so one or two free slots bypass it. |
| REC-038 | HIGH | Cleanup decrements local inventory count based on command outcomes without authoritative final inventory reconciliation. |
| REC-039 | MEDIUM | Cleanup bookkeeping by item name confuses individual copies. |

### REC-004–REC-039 supporting source areas

- `dod_bot_pkg/equipment.py`: `loot_corpse_all()`, `loot_corpse_multipass()`, `manage_carry_and_weight()`, `verify_and_sacrifice_corpse()`, `_is_protected_item()`.
- `dod_bot_pkg/orchestrator.py`: corpse recovery invocation, sacrifice invocation, and recovery task scheduling.
- `dod_bot_pkg/db.py`: corpse/recovery persistence, keep-item storage, item identity and inventory records.
- `dod_bot_pkg/parser.py`: parsed item events and inventory-related evidence.
- The earlier detailed conversation ledger contains the specific failure chains and test designs. Revalidate line numbers against the current target commit before implementation.

## Quest subsystem findings

### REC-040 — Announced reward items are treated as encountered items, not acquired items

**Severity:** HIGH — inventory integrity.  
**Status:** PRESENT by source inspection.  
**Evidence:** `dod_bot_pkg/quests.py::_log_quest_reward_items()` extracts item names from reward text and calls `catalogue.log_item_encounter(..., source="quest_reward", enqueue_identify=True)`. If no catalogue is present, it creates/queues item identification through the fallback path. No fresh inventory check, successful-get evidence, or verified grant is required in this path.  
**Impact:** A possible reward can enter item discovery/identification flows despite not being owned. Downstream equipment, sale, stow, or resource decisions must not interpret this record as inventory ownership.  
**Fix:** Store reward candidates separately with states `reward_announced`, `reward_acquisition_pending`, `reward_acquired`, and `reward_rejected`; retain quest/completion identity and provenance. Promote to owned inventory only after a fresh inventory snapshot or trustworthy server grant event.  
**Tests required:** announced-but-not-granted item; delayed grant; inventory confirmation; failed/partial grant; reconnect before confirmation; duplicate reward announcements; ensure candidate never appears in owned inventory or equipment scoring.

### REC-041 — Reward-text splitting can invent item names

**Severity:** HIGH — catalogue contamination.  
**Status:** PRESENT by source inspection.  
**Evidence:** `dod_bot_pkg/quests.py::_extract_item_reward_names()` splits reward text on commas and `and`, then accepts most remaining fragments of at least three characters outside a small exclusion set.  
**Impact:** Descriptive prose, currency clauses, compound item names, and unknown reward wording can be misclassified as item names, polluting catalogue and identify queues.  
**Fix:** Parse known numeric reward formats and item-reward clauses separately. Preserve unknown fragments as raw evidence. Require explicit item-shaped evidence and a confidence threshold before creating an item candidate.  
**Tests required:** compound names containing “and”; prose-only reward; mixed XP/gold/item text; commas inside item names; unknown currency wording; empty and malformed reward text.

### REC-042 — Location arrival can trigger quest completion without server confirmation

**Severity:** HIGH — completion-state integrity.  
**Status:** PRESENT by source inspection; live game semantics remain unverified.  
**Evidence:** `dod_bot_pkg/quests.py` `visit_location` handling calls `_complete_quest()` when the destination is considered reached and there is no pending turn-in step. It can pass stored `quest.rewards_text` without a current completion/reward response.  
**Impact:** Objective arrival may be mistaken for quest completion; expected rewards may be logged as realized rewards. This may be legitimate for a server-defined auto-completing location quest, but that rule must be supported by captured server output or verified game mechanics before being generalized.  
**Fix:** Separate objective completion from quest completion. Require authoritative completion evidence. If location-only quests auto-complete, add a narrowly scoped rule backed by real captured output. Never infer actual reward amounts from assignment descriptions.  
**Tests required:** destination reached without completion message; location-only auto-completion with verified fixture; pending turn-in; unrelated room look; stale destination identity; delayed completion announcement.

### REC-043 — Expected rewards can be recorded as actual rewards

**Severity:** HIGH — progression metrics integrity.  
**Status:** PRESENT by source inspection.  
**Evidence:** Several completion paths use `_extract_reward_from_text()` with stored quest reward text as fallback. `_complete_quest()` extracts XP/glory/quest points/gold from the resulting text. `LearningEngine.parse_reward_values()` parses XP, QP, and gold from text; `get_quest_metrics()` sums completion-log values into total rewards and XP/hour.  
**Impact:** Assignment expectations can inflate realized reward metrics when completion output does not confirm the amounts. This affects quest-vs-hunting comparisons and progression planning.  
**Fix:** Keep `expected_rewards` and `observed_rewards` separate. Only authoritative completion evidence populates realized metrics. Unknown stays unknown, not expected value or fabricated zero. Preserve raw response and reconcile delayed reward evidence against the completion identity.  
**Tests required:** stored expected reward with no completion reward; partial observed reward; delayed reward update; conflicting expected/observed values; missing amount; ensure XP/hour excludes unverified reward values.

## Additional quest reward accounting observations from the same target

1. `_record_quest_completion()` routes through `LearningEngine.record_quest_completion()` when available; the learning method calls `db.record_quest_completion_reward()`. The fallback path calls the DB method directly. This creates multiple write boundaries that should be unified under an idempotent completion operation.
2. `LearningEngine.get_quest_metrics()` sums completion-log rows. Duplicate rows therefore inflate totals and completion count unless uniqueness is enforced at the DB layer.
3. The inspected completion log schema/API does not retain glory in the same way as XP/QP/gold; historical glory reporting is incomplete.
4. The already-completed branch previously inspected can backfill XP/QP/gold but omits glory reconciliation. Do not re-credit glory blindly; reconcile observed reward history and current character state separately.
5. The reward-item path logs an encounter/queues identify work; it does not establish possession.
6. Multiple completion entry points exist, including questmaster completion, turn-in, scripted interactions, riddles, visit-location, phrase, and item delivery. They need a shared completion evidence contract to avoid different trust levels.
7. A separate transaction/idempotency audit identified risk from quest status and reward-history operations being committed independently. Use one durable completion identity and resumable processing; do not rely on sequential status checks alone.

## Batch summary and priority

| Priority | Workstream | Findings |
|---|---|---|
| P0 | Recovery and execution safety | REC-004–REC-029, REC-038 |
| P1 | Corpse loot, capacity and item identity | REC-030–REC-037, REC-039 |
| P1 | Quest reward and completion integrity | REC-040–REC-043 |

**Recommended repair order:** first restore authoritative state and fail-closed behavior (death/corpse identity, actual room, fresh threats, timer validity, command throttles); next make corpse loot capacity-aware and item-instance-safe; then repair quest completion evidence, expected-vs-observed rewards, idempotent accounting, and acquired-item reconciliation. Do not implement reward automation on top of untrusted completion or inventory state.

## Audit branch change record

- Feature branch: `work/cartobot-fast-track-2027-01-01`.
- Previously recorded mapper correction: `dod_bot_pkg/mapper.py::parse_look_block()` discards departure-room content before the final falling transition and parses only the landing-room block; regression test added in `tests/test_mapper.py`. Source inspection confirmed the newline join correction. No test execution was performed.
- Current audit documentation addendum is intended to be committed to this feature branch. No changes to `main`, production DB, logs, credentials, or live MUD state are part of this work.

## Ongoing logging protocol

For every future target, append a finding before moving to the next target. Each entry must include: stable ID; severity; status (`PRESENT`, `PARTIAL`, `FIXED`, `NOT REPRODUCIBLE`, `BLOCKED`, or `HYPOTHESIS`); repository commit/ref; exact path/function and line anchors; source evidence; root cause; failure chain; impact; carefully scoped fix; cross-component interactions; regression tests; test execution status; live verification status; Cartobot (3) comparison or explicit “no equivalent”; and duplicate/cross-reference links. Do not claim the Library or GitHub is updated until the write response confirms success, and do not claim tests passed unless actually executed.
