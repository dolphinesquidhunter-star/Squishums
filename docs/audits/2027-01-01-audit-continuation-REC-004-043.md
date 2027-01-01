# Squishums / Dawn of Demise — Audit Continuation Ledger (REC-004–REC-057)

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
**Impact:** Assignment expectations can inflate realized reward metrics when completion output does not confirm the amount. This affects quest-vs-hunting comparisons and progression planning.  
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

---

# Expanded engineering specifications — REC-040–REC-052

The sections below supersede the condensed descriptions above where they provide more detail. Keep the original summary rows for quick scanning; these specifications are the implementation handoff. Source anchors are line numbers in the recorded feature-branch snapshot and must be revalidated against the exact implementation commit before coding.

## REC-040 — Reward announcements are promoted into the item catalogue/identify queue without acquisition proof

- **Severity / class:** HIGH; inventory truth, resource waste, catalogue contamination.
- **Status:** PRESENT in source path; downstream ownership side effects require full caller audit.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `quests.py` SHA `21dad104e2b74157998e108463c84e5aeb747ae1`; `catalogue.py` SHA `5307fd2b0864ce154a7bb380da9cd1ee725632f7`.
- **Exact anchors:** `dod_bot_pkg/quests.py::_complete_quest()` lines 3307–3317 calls `_log_quest_reward_items(rewards_text)`; `_log_quest_reward_items()` and `_extract_item_reward_names()` are earlier in the same file (revalidate their line numbers in the current ref). `dod_bot_pkg/catalogue.py::log_item_encounter()` lines 354–432 upserts the global item record and enqueues identify at lines 427–430 when the item is not considered identified.
- **Observed behavior:** Completion text is split into candidate item names. Each candidate is passed to the catalogue with source `quest_reward` and identification enqueue enabled. The catalogue's `log_item_encounter()` writes an item knowledge record with source/provenance, may create keep-item protection for names containing “key”, and enqueues identify work for items not already classified as identified. This function is an item-knowledge catalogue, not an owned-inventory insertion; however, its records are later consumed by equipment/identify systems. The current reward path does not establish that the reward was actually granted or that it appears in a fresh character inventory.
- **Root cause:** A single `log_item_encounter()` API is used for distinct semantic events: observed in world/corpse/shop and merely named in reward text. There is no separate reward-candidate entity/state and no acquisition evidence contract.
- **Failure chain:** expected/announced reward text → item-name extraction → global catalogue upsert → identify queue/loadout re-evaluation flag → identify worker or later item workflow attempts to process an item whose possession has not been established. Depending on downstream callers, this can waste resources, pollute item-source evidence, and tempt future code to treat catalogue existence as inventory ownership.
- **Cross-component interactions:** `quests.py`; `catalogue.py::log_item_encounter()`; `db.py` item catalogue and identify queue; `equipment.py` identify/equip logic; inventory parser and `db.py::set_inventory_snapshot()`; orchestrator identify/loadout scheduling. Do not conflate catalogue knowledge, item sightings, owned inventory, and equipped gear.
- **Required repair:** introduce a durable `quest_reward_candidates` (or equivalent typed reward-evidence table) with character identity, quest completion identity, item candidate, raw reward text, parse confidence, provenance, first/last observation, and acquisition state (`announced`, `pending`, `acquired`, `not_granted`, `ambiguous`). Keep the candidate out of owned inventory and ordinary equip/sell/stow decisions. Only promote after a fresh inventory snapshot or a verified server grant event tied to the local character. If the game announces a reward before it appears in inventory, keep it pending and reconcile later. Do not infer acquisition from an announcement alone. Preserve existing catalogue facts as knowledge, but tag their evidence as reward-announcement-only.
- **Acceptance criteria:** a reward announcement can create a candidate but cannot increase owned inventory count, satisfy a fetch quest, become equip-eligible, or be sold/stowed; a verified grant transitions the candidate exactly once; a missing/failed grant remains pending or rejected; reconnect safely resumes reconciliation; one character's reward never leaks into another character's inventory.
- **Regression tests:** (1) announcement with no inventory change; (2) announcement followed by delayed grant; (3) grant before announcement; (4) partial reward list; (5) repeated identical announcement; (6) same item already owned before quest; (7) two copies and duplicate item names; (8) reconnect with pending candidate; (9) multi-character isolation; (10) ensure catalogue presence alone does not satisfy fetch objective or equip precondition.
- **Verification:** source-inspected only; no tests run; no live grant behavior verified.
- **Cartobot (3):** no equivalent quest-reward subsystem; no direct port. Cartobot corpse loot verifies item retrieval through its iterative loot workflow, but that is not evidence for quest reward announcements.
- **Dependencies / links:** REC-041 (candidate parsing), REC-043 (trustworthiness of completion/reward evidence), REC-044 (identify queue ownership preflight), REC-006/REC-035/REC-038/REC-039 (inventory freshness and item identity).

## REC-041 — Heuristic reward-text splitting manufactures item candidates

- **Severity / class:** HIGH; false entity extraction and catalogue pollution.
- **Status:** PRESENT in source logic; exact false positives depend on live reward strings.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `quests.py` SHA `21dad104e2b74157998e108463c84e5aeb747ae1`.
- **Exact anchor:** `dod_bot_pkg/quests.py::_extract_item_reward_names()`; called by `_log_quest_reward_items()` and ultimately by `_complete_quest()` around lines 3307–3317. Re-fetch the function to capture its exact current line span before implementation.
- **Observed behavior:** The parser splits reward text on commas and the word `and`, then accepts most remaining fragments of length at least three after a small exclusion filter. It is not a grammar for the game's reward syntax and does not require a recognized item-introduction phrase or item-specific evidence.
- **Root cause:** Generic punctuation/conjunction splitting is being used as semantic entity extraction. The parser lacks typed reward components and does not preserve ambiguous fragments as unresolved evidence.
- **Failure chain:** reward prose → fragments → false item names → `log_item_encounter()` → catalogue rows/identify jobs/possible keep-item or loadout reevaluation side effects.
- **Required repair:** parse into a typed result: `xp`, `glory`, `quest_points`, `gold`, `item_candidates`, `unparsed_fragments`. Recognize item clauses only through validated server wording or explicit structured patterns. Preserve the full original string and token offsets. Never split compound names on a bare conjunction unless the surrounding grammar proves it separates reward clauses. Unknown fragments remain unresolved and do not create catalogue entries.
- **Acceptance criteria:** no item candidate is emitted from prose-only text; a compound item name remains intact; mixed reward text yields correct numeric fields and only explicitly introduced item candidates; malformed text remains available for review without side effects.
- **Regression tests:** compound names with “and”; commas inside names; descriptive prose; currency and numeric clauses; singular/plural item wording; articles and flags; empty strings; malformed/unknown reward formats; multiple item rewards; unrelated sentence containing an `and`.
- **Verification:** source-inspected only; no tests run; actual broadcast grammar not confirmed against live transcripts.
- **Cartobot (3):** no quest reward text parser equivalent.
- **Dependencies / links:** REC-040, REC-043.

## REC-042 — Location arrival can mark a quest completed without authoritative completion evidence

- **Severity / class:** HIGH; quest lifecycle correctness.
- **Status:** PRESENT in source; whether particular location-only quests auto-complete is UNVERIFIED game behavior.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `quests.py` SHA `21dad104e2b74157998e108463c84e5aeb747ae1`.
- **Exact anchor:** `dod_bot_pkg/quests.py` visit-location handler around lines 4555–4580. When `arrived` is true and there is no pending turn-in, it sets `rew = quest.get("rewards_text") or "location_visited"`, calls `_complete_quest(quest, rewards_text=rew)`, and returns `completed=True`.
- **Observed behavior:** Destination match alone is sufficient in this branch. Stored quest assignment reward text can be passed to completion as though it were completion reward evidence.
- **Root cause:** Objective-step completion and overall quest completion are conflated for location-only quests; the branch has no explicit authoritative completion predicate.
- **Failure chain:** mapper/room identity matches destination → visit objective marked successful → `_complete_quest()` writes completed status and history → expected rewards may be extracted and reported as realized (REC-043) → future planner no longer works the quest and learning metrics count a potentially unconfirmed completion.
- **Required repair:** represent objective completion independently (`objective_done`) from quest completion (`quest_completed`). Require one of: (a) verified server completion announcement/response; (b) validated, narrowly scoped auto-completion rule backed by captured real server output; or (c) explicit questmaster/turn-in confirmation. Store destination-arrival evidence separately. A generic `location_visited` string must not be treated as reward evidence. If live semantics are unknown, hold the quest in `awaiting_completion_verification` rather than guessing.
- **Acceptance criteria:** arriving at a destination marks only the objective done unless an authoritative completion rule applies; the quest remains active/awaiting verification; no reward values are credited from assignment text; confirmed auto-completing quests still complete through a fixture-backed rule.
- **Regression tests:** destination reached without completion response; destination reached with verified auto-completion transcript; pending turn-in; stale room identity; destination alias collision; delayed completion announcement; room sync uncertainty; no reward text; assignment reward text present but no completion event.
- **Verification:** static source evidence; no live quest behavior verified; no tests run.
- **Cartobot (3):** no quest lifecycle equivalent.
- **Dependencies / links:** REC-043, prior turn-in lifecycle audit, announcement matching audit, REC-015 mapper destination confirmation.

## REC-043 — Expected reward values can be persisted as realized completion rewards

- **Severity / class:** HIGH; progression metrics and reward-history integrity.
- **Status:** PRESENT in source.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `quests.py` SHA `21dad104e2b74157998e108463c84e5aeb747ae1`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`.
- **Exact anchors:** `quests.py::_record_quest_completion()` lines 1311–1344 routes reward text to `LearningEngine.record_quest_completion()` or parses it through `LearningEngine.parse_reward_values()` and `db.record_quest_completion_reward()`. `_complete_quest()` lines 3221–3239 extracts numeric values from `rewards_text`; lines 3307–3317 record those values. The location branch around 4570 can supply stored assignment reward text. The exact `LearningEngine.get_quest_metrics()` and DB table lines must be revalidated before implementation.
- **Observed behavior:** `_complete_quest()` derives XP/glory/QP/gold from the supplied text when explicit numeric arguments are absent. Some completion paths pass `_extract_reward_from_text(response, quest.get("rewards_text"))`, and the visit-location branch passes `quest.rewards_text` directly. `_record_quest_completion()` then stores parsed numeric reward values. The learning metrics aggregate completion-log values, so expected amounts can become observed totals.
- **Root cause:** one `rewards_text` field is overloaded for assignment expectations, completion response text, and actual reward evidence. No field-level provenance or confidence gate separates those meanings.
- **Failure chain:** assignment stores expected rewards → completion path lacks explicit reward output → fallback uses assignment text → numeric parser extracts expected values → completion log records them → quest metrics aggregate them → planner may compare quest/hunt efficiency using fabricated realized rewards.
- **Required repair:** split `expected_rewards_text/expected_reward_values` from `observed_rewards_text/observed_reward_values`; include source/provenance and confidence. Only authoritative completion output, verified character-state delta, or explicitly validated server reward event may populate realized metrics. Missing values stay `NULL`/unknown, not zero and not expected values. Delayed messages should update the same completion record by durable completion identity. Do not locally credit XP or gold from announcements; server character state is authoritative. Glory needs separate idempotent reconciliation and historical logging.
- **Acceptance criteria:** expected rewards remain visible for planning but never affect realized metrics; partial observed rewards update only observed fields; delayed reward evidence reconciles without duplicate completion; unknown values are excluded from arithmetic or reported as unknown; metrics show provenance and sample completeness.
- **Regression tests:** expected values only; observed values only; expected plus conflicting observed values; partial reward response; delayed response; duplicate announcement; no numeric reward; `NULL` values in averages; location completion with stored reward text; already-completed record receiving richer later evidence; no duplicate glory credit.
- **Verification:** source-inspected only; no tests run; no live reward messages or character-state deltas verified.
- **Cartobot (3):** no quest accounting equivalent.
- **Dependencies / links:** REC-040–REC-042; prior reward-accounting audit concerning non-atomic writes, missing glory history/backfill, and duplicate completion logs; announcement matching audit.

## REC-044 — Identify/equipment workflows need an explicit owned-item precondition, not catalogue existence

- **Severity / class:** MEDIUM-HIGH; inventory correctness and avoidable command/resource use.
- **Status:** PARTIAL / NEEDS CALLER-COMPLETE VERIFICATION. The current reward path can enqueue identify for an unconfirmed reward candidate (REC-040); the generic identify/equip APIs do not themselves establish ownership. Existing important callers sometimes provide their own pickup/purchase gate, so do not claim every caller is unsafe.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `catalogue.py` SHA `5307fd2b0864ce154a7bb380da9cd1ee725632f7`; `equipment.py` SHA `c0be904216a4d7f8f35939b68f6eb2ecb39361f9`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`.
- **Exact anchors:** `catalogue.py::log_item_encounter()` lines 354–432 enqueues identify work at 427–430 for any not-yet-identified catalogue item. `db.py::set_inventory_snapshot()` / `get_inventory_snapshot()` lines 6178–6201 stores a separate name/keyword snapshot without item keys, counts, freshness timestamp, or source metadata. `equipment.py::equip_if_upgrade()` begins at line 1593 and evaluates the supplied item through `score_item()`; the method itself has no explicit fresh-inventory membership preflight before scoring/issuing equip operations. Known orchestrator callers at lines 993–1000 and 1913–1920 include `picked_up`/`bought` gates; corpse-loot caller in `equipment.py` around 3986–3991 follows a successful get/identify flow. Those caller gates are useful but do not protect future/new callers or identify queue entries created by REC-040.
- **Observed behavior:** catalogue records and inventory snapshots are separate concepts. The inventory snapshot retains only name and keyword. The generic equip method accepts an item key or dict and checks identification/usability/slot, not whether the exact item is currently owned. Current selected callers gate equip after pickup/purchase, but the identify queue can still be populated by a reward announcement without possession proof.
- **Root cause:** item knowledge, item ownership, and item-instance state are not represented as distinct typed records. Ownership preconditions are distributed across callers rather than enforced at the action boundary. Inventory snapshots lack timestamp, character binding at item level, item key, and reliable multiplicity.
- **Failure chain:** non-owned reward candidate → identify queue → identify worker targets candidate; if item absent, commands can fail or waste resources. A future caller that passes a catalogue item directly to `equip_if_upgrade()` could attempt to equip something not owned. Name-only inventory snapshots also make duplicate copies and stale ownership difficult to reconcile.
- **Required repair:** define one `OwnedItemEvidence` resolver backed by a fresh, character-scoped inventory snapshot and/or authoritative acquisition event. Make identify/equip actions require an ownership proof token or explicit source-specific evidence (successful pickup, purchase, or server grant). At the action boundary, revalidate ownership and freshness immediately before issuing commands. Queue entries should carry reason and ownership state; reward-announced candidates must not enter the actionable identify queue until acquired. Preserve duplicate counts and item identity where available. If the MUD only exposes names, model count + normalized name + keyword + snapshot timestamp, and mark instance identity as unavailable rather than inventing one.
- **Acceptance criteria:** unowned catalogue item cannot be identified/equipped by autonomous workflow; owned item can be processed after fresh inventory sync; stale inventory causes a safe refresh/block rather than assuming ownership; duplicate copies preserve counts; character switching cannot leak ownership; current caller-level pickup/purchase gates continue to work.
- **Regression tests:** catalogue-only item; quest-announced item absent from inventory; stale snapshot; fresh snapshot with one copy; two identical copies; item removed after snapshot; purchase confirmation followed by inventory lag; pickup confirmation followed by failed get; reconnect with old snapshot; direct `equip_if_upgrade()` invocation with non-owned key; character isolation.
- **Verification:** static source inspection only; no tests run. Current caller audit was partial, not exhaustive; mark this finding PARTIAL until all call sites and identify-queue consumers are enumerated.
- **Cartobot (3):** its corpse retrieval loop is evidence of pickup-oriented processing but no direct quest reward lifecycle equivalent.
- **Dependencies / links:** REC-006, REC-033, REC-035, REC-038, REC-039, REC-040, REC-041. Must be coordinated with inventory freshness and duplicate-item fixes.

## REC-004–REC-039 — Detail backfill status

The compact table above is an index, not a complete Hydrogen implementation specification. Detailed notes retained in the prior conversation summary include affected modules/functions, root causes, and test scenarios for many of these IDs. The following must still be completed before the ledger can be called a fully self-contained implementation handoff:

- **REC-004–REC-029:** backfill individual exact source anchors, commit hashes, current status, recovery-state transition diagrams, and cross-links; revalidate against the current feature branch because some changes may have occurred after the original observations.
- **REC-030–REC-039:** backfill exact source anchors and separate the confirmed defect from the Cartobot comparison. Specifically test the current multipass threshold and orchestrator call condition together, and preserve the correction that `loot_corpse_multipass()` exists.
- For every ID, add Hydrogen disposition, implementation commit, test command/output, and live-verification blocker as work progresses. These fields remain OPEN until actually supplied.

Do not describe the ledger as complete until these backfills and the older master crosswalk are done.

---

# Next audit batch — identify queue and acquisition workflow (REC-045–REC-046)

## REC-045 — Identify queue drains catalogue candidates without checking current ownership first

- **Severity / class:** MEDIUM-HIGH; unnecessary commands/resource consumption and false processing of non-owned items.
- **Status:** PRESENT for missing preflight; actual game response varies and is not live-verified.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `catalogue.py` SHA `5307fd2b0864ce154a7bb380da9cd1ee725632f7`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`; `equipment.py` SHA `c0be904216a4d7f8f35939b68f6eb2ecb39361f9`.
- **Exact anchors:** `catalogue.py::drain_identify_queue()` lines 1262–1286 fetches pending rows and calls `self.identify_item(kw, item_name_hint=row["item_name"])` for each row without checking inventory membership first. `db.py::get_pending_identify_queue()` lines 11796–11801 selects every `pending` row ordered by `queued_at`. `catalogue.py::identify_or_inspect_item()` lines 806–904 may cast identify and then fall back to `examine`, `value`, and `compare`. `equipment.py::identify_item()` lines 1198–1241 checks parsed identification and recognizes some “not held/not carrying” response phrases only after the commands have been sent; it then marks the queue row `not_held`.
- **Observed behavior:** the identify queue is populated from catalogue encounter sources, not exclusively from owned inventory. REC-040's quest reward path is one such source; mob equipment inspection and other discovery paths also log items. Queue draining processes pending entries indiscriminately. A missing-item response is handled after an identify/inspect attempt rather than through an inventory preflight.
- **Root cause:** queue semantics mean “item knowledge needs identification,” but the executor assumes “item can be targeted by the character now.” The DB queue has no ownership state or acquisition evidence field.
- **Failure chain:** world/shop/mob/reward observation → catalogue record and identify queue entry → queue drain → identify/examine/value/compare command sent → server reports item absent or gives ambiguous response → queue marked `not_held` or remains unresolved/retried. This wastes a command and may consume class resource when the spell path is used. It also hides the distinction between “known item, not owned” and “owned but unidentified.”
- **Required repair:** split identification of *world knowledge* from identification of *held items*. Add an ownership/acquisition preflight before the action; if not held, retain the item as catalogue knowledge with status `not_owned`/`awaiting_acquisition` and do not issue character-held identify commands. A mob-worn item may need a separate inspect-mob path, not an inventory identify path. The queue should encode target context (`held_item`, `mob_equipment`, `shop_listing`, `quest_reward_candidate`) and only dispatch to a compatible executor. Do not use `not_held` as terminal rejection of the item knowledge itself.
- **Acceptance criteria:** pending catalogue-only items do not cause held-item commands; acquired items become eligible after fresh inventory proof; mob gear is handled through mob inspection if supported; reward candidates remain non-actionable until acquired; no item knowledge is lost when a candidate is not owned.
- **Regression tests:** queue item from mob gear but not held; quest reward candidate absent; shop listing candidate; item acquired later; stale inventory; inventory parser says absent; explicit “not carrying” response; identify-capable and fallback classes; ensure no spell/resource expenditure for non-owned candidate; character isolation.
- **Verification:** source-inspected only; no tests run; live server command semantics unverified.
- **Cartobot (3):** no identify queue analogue suitable for direct port.
- **Dependencies / links:** REC-040, REC-044, REC-006, REC-038/039.

## REC-046 — Identify queue retries have no durable retry ceiling or backoff policy

- **Severity / class:** MEDIUM-HIGH; repeated command traffic and resource churn.
- **Status:** PRESENT in queue API and drain loop.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `catalogue.py` SHA `5307fd2b0864ce154a7bb380da9cd1ee725632f7`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`.
- **Exact anchors:** identify queue schema in `db.py` lines 1668–1677 includes `attempts` but no `next_attempt_at`, `last_attempt_at`, `last_error`, or terminal failure reason. `db.py::get_pending_identify_queue()` lines 11796–11801 filters only `status='pending'`; it does not cap attempts or respect retry time. `db.py::increment_identify_queue_attempt()` lines 11803–11808 increments the counter without changing status or scheduling a delay. `catalogue.py::drain_identify_queue()` lines 1262–1286 retries each pending row on each drain call and increments attempts on unsuccessful identification.
- **Observed behavior:** the attempt counter is recorded but does not influence selection or retry timing. The drain method has a per-call `max_items` limit, but this is not a durable per-item retry policy. CommandGate cooldowns may temporarily suppress individual command forms; they do not replace a queue-level retry schedule, permanent-failure classification, or a bounded attempt policy.
- **Root cause:** attempts are telemetry only. Queue state machine has pending/done-like statuses but no explicit transient-failure, deferred, exhausted, or retry-due state.
- **Failure chain:** item cannot be identified (not held, unsupported item, parser mismatch, unavailable spell/book, transient server failure) → attempt incremented → row remains pending → subsequent drain selects it again → repeated commands/cooldown churn and repeated resource checks until another path marks it done or the queue is manually changed.
- **Required repair:** introduce explicit statuses (`pending`, `deferred`, `not_owned`, `done`, `needs_review`, `exhausted`) plus `attempts`, `last_attempt_at`, `next_attempt_at`, `last_outcome`, and reason. Classify transient versus permanent failures. Apply bounded exponential backoff with jitter only if needed, a conservative max-attempt policy, and manual/automatic reactivation when ownership or capability changes. Re-evaluate character class/resource capability before each attempt. Keep CommandGate as the sole execution path and respect global stop/rate-limit controls.
- **Acceptance criteria:** a transient failure is not retried before due time; permanent not-owned/unsupported outcomes are not repeatedly dispatched; acquiring the item or unlocking identify can requeue it once; max attempts transition to an inspectable terminal state; global kill switch/CommandGate still blocks all commands.
- **Regression tests:** repeated transient timeout; unsupported identify class; not-owned result; parser mismatch; item becomes held; identify skill unlock; verified identify book becomes available; max-attempt exhaustion; restart preserves retry schedule; global stop during drain; mixed queue rows do not exceed command budget.
- **Verification:** source-inspected only; no tests run.
- **Cartobot (3):** no equivalent identify-queue policy.
- **Dependencies / links:** REC-040, REC-044, REC-045, and global command-burst safety REC-022.

## REC-047 — Previously `not_held` identify entries are not reactivated when the item is later acquired

- **Severity / class:** MEDIUM-HIGH; delayed acquisition lifecycle and catalogue completeness.
- **Status:** PRESENT by SQL/source inspection.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`; `equipment.py` SHA `c0be904216a4d7f8f35939b68f6eb2ecb39361f9`; `catalogue.py` SHA `5307fd2b0864ce154a7bb380da9cd1ee725632f7`.
- **Exact anchors:** `equipment.py::identify_item()` lines 1230–1241 marks an identify-queue row with status `not_held` when the raw identify/inspect output contains one of the recognized not-held phrases. `db.py::enqueue_identify_item()` lines 11775–11794 uses `INSERT ... ON CONFLICT(item_key) DO UPDATE SET item_name, keyword, source`; it does not reset `status`, `attempts`, or `identified_at`. `catalogue.py::log_item_encounter()` lines 427–430 calls `enqueue_identify_item()` for an item that is not already identified.
- **Observed behavior:** An item can enter the queue, be attempted while not held, and be marked `not_held`. If the same canonical `item_key` is encountered again later after acquisition, the enqueue upsert updates descriptive fields but leaves status `not_held`. `get_pending_identify_queue()` selects only `status='pending'`, so the row is not selected again.
- **Root cause:** queue re-enqueue semantics do not distinguish a terminal “not held at that time” result from a permanently terminal identification result. The upsert preserves the old status for every conflict.
- **Failure chain:** item catalogue observation → pending identify row → no ownership preflight (REC-045) → `not_held` result → status set to `not_held` → item later acquired and encountered/logged again → enqueue conflict updates metadata but not status → queue query excludes it → item remains unidentified unless another independent direct identification path happens to process it.
- **Required repair:** treat `not_held` as a deferred ownership state, not a permanent terminal state. When fresh acquisition evidence is recorded, transition the same item candidate/queue entry to `pending` (or a dedicated `ready` state), clear stale retry metadata, and retain historical attempt information. Do not blindly reset `done` entries; only reactivation should occur on a meaningful acquisition event or explicit re-identification request. Prefer an explicit state-transition method over broad SQL upsert side effects.
- **Acceptance criteria:** a not-held item remains dormant while absent; a verified later pickup/purchase/grant reactivates exactly one identify task; repeated catalogue sightings while still absent do not churn the queue; already identified `done` items are not needlessly requeued; character ownership is respected.
- **Regression tests:** (1) enqueue then mark `not_held`; (2) re-enqueue same key without acquisition remains deferred; (3) verified acquisition reactivates it; (4) repeated acquisition event is idempotent; (5) `done` row stays done absent explicit re-identification; (6) two characters do not reactivate each other's item rows; (7) restart preserves state.
- **Verification:** source/SQL inspection only; no tests run.
- **Cartobot (3):** no equivalent identify queue.
- **Dependencies / links:** REC-040, REC-044, REC-045, REC-046; coordinate with the ownership evidence model rather than fixing queue status in isolation.

## REC-048 — Identifying a potion/scroll increments owned consumable count without acquisition evidence

- **Severity / class:** HIGH; consumable inventory/accounting correctness and unsafe resource planning.
- **Status:** PRESENT by source inspection; downstream use decisions require separate audit.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `catalogue.py` SHA `5307fd2b0864ce154a7bb380da9cd1ee725632f7`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`.
- **Exact anchors:** `catalogue.py::_record_identified_output()` lines 730–804 calls `db.upsert_consumable(..., count_delta=1, identified=True, ...)` for any parsed potion/scroll item type. `db.py::upsert_consumable()` lines 11247–11288 adds `count_delta` to the existing count when the same `item_key` already exists; for a new row it initializes count from `count_delta` (defaulting to one if no count is supplied).
- **Observed behavior:** successful identification of a potion or scroll changes the consumables table count by +1. The code path is an identify/inspect result handler, not an acquisition event handler. Re-identifying an already-known consumable can therefore increment the count again even if no new copy was acquired. The same path can be reached from identify-queue entries sourced from observations/reward text (REC-040/045), so item knowledge and inventory quantity can become conflated.
- **Root cause:** `upsert_consumable()` is being used both to persist item classification/effects and to mutate owned quantity. `count_delta=1` encodes an acquisition assumption into the identification operation.
- **Failure chain:** item is observed or reward-announced → identify task runs → identify output classifies it as potion/scroll → consumables row increments count → survival/planner logic may believe an extra usable consumable is held → use command may be planned against nonexistent stock or reserve accounting becomes inaccurate.
- **Required repair:** make identification update metadata only (`count` unchanged / `count_delta=None`). Quantity changes must come from explicit acquisition evidence (fresh inventory delta, verified pickup/buy/grant) and consumption evidence (verified use/consumption message or inventory delta). Separate `known_item`, `owned_count`, and `identified` state. For initial inventory reconciliation, set an authoritative count rather than adding a delta. Make acquisition event IDs idempotent so replayed messages cannot double-increment.
- **Acceptance criteria:** repeated identify/inspect of one consumable leaves owned count unchanged; identifying a catalogue-only potion does not create owned stock; confirmed pickup increments exactly once; inventory snapshot sets actual quantity; verified use decrements exactly once; reconnect/replay does not change counts absent new evidence.
- **Regression tests:** new potion identification without acquisition; existing potion re-identification; duplicate identify queue run; scroll discovered on mob equipment; quest reward candidate not granted; confirmed get; confirmed shop purchase; inventory reports 3 copies; one verified use; repeated use message; restart/replay idempotency.
- **Verification:** source and SQL logic inspected; no tests run; no live consumable grant/use transcript verified.
- **Cartobot (3):** no equivalent consumable inventory ledger for quest rewards; no direct port.
- **Dependencies / links:** REC-040, REC-044–REC-047, REC-006, REC-038/039. Must be repaired as part of one evidence-based inventory quantity model, not as an isolated counter adjustment.

## REC-049 — Consumable-use accounting decrements stock on ambiguous non-empty output

- **Severity / class:** HIGH; owned-stock correctness, resource planning, and recovery reliability.
- **Status:** PRESENT in the generic consumable executor by source inspection. Whether particular game messages trigger the gap is not live-verified.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `supplies.py` SHA `df4180b20a84519dbde9cd8e9041ac2211f58c88`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`.
- **Exact anchors:** `supplies.py::use_consumable()` lines 1649–1810 sends `quaff <keyword>` or `recite <keyword>`. It rejects a few known stomach-full, permanent-rejection, and no-effect patterns, checks `res.outcome == 'ok'`, and checks only that `joined` is non-empty before decrementing. For single-use items it calls `db.decrement_consumable(item['item_key'], 1)` at approximately line 1806. `db.py::decrement_consumable()` lines 11387–11399 subtracts from cached count and commits. The generic path does not require a recognized positive consumption confirmation nor reconcile a post-use inventory snapshot before decrementing.
- **Observed behavior:** any non-empty response not matching the small refusal/no-effect regex set can pass the use accounting gate when the transport reports `ok`. A generic acknowledgement, unrecognized refusal, parser mismatch, or unrelated text can therefore be interpreted as a successful consumption and reduce cached stock. This is a source-level weakness in the success predicate; actual triggering response text is unverified.
- **Root cause:** negative-pattern filtering plus non-empty output is used as a substitute for positive evidence. The method conflates command dispatch/transport success with in-game item consumption.
- **Failure chain:** planner selects a consumable based on cached count → use command sent → server response is non-empty but not a known refusal phrase → `outcome == ok` → count decremented → subsequent healing/survival/recovery logic underestimates available stock and may buy or seek supplies unnecessarily. If the command did not consume the item, the local ledger diverges from the character inventory.
- **Required repair:** define item-type/verb-specific positive success grammars from captured DoD output, with explicit unknown/ambiguous outcomes that do not mutate quantity. Prefer a verified inventory before/after delta when available. Record a pending-use intent before dispatch and finalize exactly once from a confirmed consumption event or authoritative inventory delta; do not decrement on transport `ok` alone. Preserve the CommandGate as the sole dispatch path.
- **Acceptance criteria:** only a verified successful quaff/recite decrements one item; empty, ambiguous, unrelated, refused, interrupted, timeout, and transport-only success responses leave count unchanged; duplicate/replayed output cannot decrement twice; inventory reconciliation can correct a prior uncertain result.
- **Regression tests:** positive potion consumption; positive scroll consumption; generic `Ok.`; unrelated room text; unknown refusal; known no-effect; stomach-full; timeout after command dispatch; disconnect after server may have processed command; duplicate response replay; multiple-use consumable; authoritative inventory delta resolving an ambiguous pending use.
- **Verification:** source inspection only; no tests run; no live use transcript checked. Treat specific server message grammar as unknown until captured.
- **Cartobot (3):** no direct consumable ledger analogue established in this pass.
- **Dependencies / links:** REC-038/039 for command-outcome versus state reconciliation; REC-048 for acquisition/identification conflation; REC-051 for authoritative snapshot reconciliation.

## REC-050 — Recall-book use decrements stock without checking for an empty or recognized success response

- **Severity / class:** HIGH; escape/recovery resource accounting and potential loss of the only verified recall resource.
- **Status:** PRESENT by source inspection; game behavior on empty/ambiguous responses is not live-verified.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `supplies.py` SHA `df4180b20a84519dbde9cd8e9041ac2211f58c88`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`.
- **Exact anchors:** `supplies.py::use_recall_book()` begins around line 1933. After `gate.send(cmd, ...)`, it checks `TOO_COMPLEX_RE` and `res.outcome != 'ok'`, but unlike `use_consumable()` and `use_identify_book()` it has no `if not joined.strip()` guard and no explicit `CONSUMABLE_PERM_REJECT_RE` / `CONSUMABLE_NOEFFECT_RE` rejection before computing remaining uses and calling `decrement_consumable()` around lines 1989–1995. The function can then attempt the optional `drop` command and returns `used=True`.
- **Observed behavior:** an `ok` transport result with empty or unrecognized output reaches the decrement path. This is weaker than the generic executor's already-incomplete positive predicate (REC-049), and it is particularly consequential because this executor handles a verified recall book that may be a recovery dependency.
- **Root cause:** the recall-book executor has a separate success path that omits the generic executor's non-empty-output guard and does not share a common verified-consumption classifier.
- **Failure chain:** recovery/planner chooses verified recall book → `read`/`recite` command returns `ok` but no usable confirmation → cached book quantity decremented → subsequent corpse recovery or emergency escape believes no book remains → unnecessary alternate recovery route or inability to use the resource despite it still being present.
- **Required repair:** route recall-book execution through a shared verified-use result classifier; require explicit positive confirmation or authoritative inventory delta before decrement. Keep “use succeeded” separate from optional post-use `drop` success; a failed drop must not undo or falsely confirm the use. Persist uncertain outcomes for reconciliation rather than consuming stock optimistically.
- **Acceptance criteria:** empty/ambiguous/unknown refusal does not decrement; confirmed use decrements exactly once; failed optional drop is reported separately; multi-use books update uses only on verified successful use; replay and reconnect are idempotent.
- **Regression tests:** empty output with `outcome=ok`; generic acknowledgement; recognized success; recognized refusal; `TOO_COMPLEX`; transport error; optional drop fails after successful use; multi-use book; duplicate/replayed success; restart between dispatch and reconciliation.
- **Verification:** source inspection only; no tests run; no live recall-book output checked.
- **Cartobot (3):** no equivalent verified recall-book accounting path identified in this audit pass.
- **Dependencies / links:** REC-049, REC-051, REC-018/023 (command result versus verified location/state), and corpse recovery REC-004–REC-029.

## REC-051 — Consumable owned counts are not reconciled from the authoritative inventory snapshot

- **Severity / class:** CRITICAL-HIGH; persistent inventory divergence after acquisition, use, drop/stow, death, corpse recovery, and reconnect.
- **Status:** PRESENT in the inspected inventory synchronization path. Exact consumable line formats and whether all item types are identifiable from inventory output remain unverified.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `equipment.py` SHA `c0be904216a4d7f8f35939b68f6eb2ecb39361f9`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`; `supplies.py` SHA `df4180b20a84519dbde9cd8e9041ac2211f58c88`.
- **Exact anchors:** `equipment.py::parse_inventory_output()` lines 2122–2208 parses item names/keywords and calls `db.set_inventory_snapshot(inv_items)` on a non-desynchronized snapshot (around line 2205); the false-empty branch preserves the prior snapshot. `db.py::set_inventory_snapshot()` / `get_inventory_snapshot()` lines 6178–6201 persist and retrieve the generic item list. `db.py::upsert_consumable()` lines 11247–11358 maintains an independent `consumables.count`; `decrement_consumable()` lines 11387–11399 changes that count. The inspected `parse_inventory_output()` path does not update, zero, or reconcile matching consumable rows. `supplies.py` consumers such as `_eligible_consumables()`, `use_consumable()`, and restock logic select based on `get_all_consumables(include_empty=False)` and its cached count, not a fresh inventory-derived quantity.
- **Observed behavior:** the system maintains two separate representations: a general inventory snapshot and a consumables stock table. The inventory parser updates the former without reconciling the latter. Consumable counts are instead mutated by selected command/identification paths (REC-048/049/050) and purchase/order-get paths. There is no inspected lifecycle reconciliation when an item disappears from inventory, appears after corpse recovery, is stowed/dropped, or is lost on death. The generic snapshot currently stores name/keyword rather than a guaranteed canonical consumable `item_key` or per-instance identity, so even a reconciliation routine needs a safe resolver and ambiguity handling.
- **Root cause:** consumable stock is treated as an independent event counter instead of a projection derived from character-scoped, fresh ownership evidence. The inventory snapshot and consumables table have no shared authoritative reconciliation contract, and generic inventory rows do not carry canonical item identity/count/instance evidence.
- **Failure chain:** consumable acquired/used/dropped/stowed/lost/recovered → generic inventory snapshot may change on next `inventory` parse → consumables count remains at prior event-counter value → supplies selector continues to use stale count → bot may attempt a missing item, skip an available item, overbuy, or incorrectly believe it has emergency healing/recall stock. Death and corpse recovery are especially risky because they change where possessions are held while this count can survive unchanged in the persistent DB. Reconnect restores persisted consumable rows but does not itself establish that their quantities still match the logged-in character.
- **Required repair:** introduce one character-scoped ownership reconciliation service shared by inventory parsing, consumable planning, acquisition, use, death, corpse recovery, and reconnect. Resolve snapshot entries to canonical `item_key` using exact known identity/keywords plus item type and provenance; preserve unresolved/ambiguous entries rather than guessing. Set authoritative counts from fresh complete snapshots (not additive deltas), and mark snapshot freshness/completeness. Handle carried bags separately and avoid treating stowed-in-bag items as absent if the inventory command omits bag contents. On false-empty/desynchronized output, retain prior values but mark them stale and prohibit destructive count changes. On death, do not blindly zero counts; transition ownership to unknown/lost/pending-corpse until fresh inventory/corpse evidence resolves it. Reconcile after verified pickup, purchase, grant, use, drop, stow, corpse loot, login/reconnect, and death recovery. Make event replay idempotent and preserve character isolation.
- **Acceptance criteria:** a fresh complete inventory snapshot deterministically reconciles known consumable counts; incomplete/false-empty snapshots cannot erase stock; ambiguous item names do not alter counts; death/reconnect cannot silently retain falsely confirmed quantities; recovered items become owned only after evidence; carried-bag contents are accounted for; all supply selectors reject stale/unknown quantities for high-risk use; command outcomes alone do not override newer authoritative snapshots.
- **Regression tests:** (1) snapshot includes one known potion; (2) snapshot excludes it; (3) two copies with count parsing; (4) same-name different item keys; (5) ambiguous keyword; (6) item in carried bag; (7) dropped/stowed item; (8) death with gear left on corpse; (9) corpse recovery reacquires item; (10) reconnect with unchanged inventory; (11) reconnect with changed inventory; (12) false-empty desync guard; (13) snapshot older than last verified acquisition/use; (14) duplicate acquisition/use parser event; (15) two characters with different counts; (16) consumable use while inventory refresh fails; (17) shop purchase confirmation followed by snapshot contradiction.
- **Verification:** source inspection only; no tests run; no death/reconnect/corpse inventory transcript verified. Severity reflects the cross-system impact and safety role of emergency consumables, not proof of a particular live failure.
- **Cartobot (3):** this pass did not establish an equivalent item-keyed consumable stock ledger; do not claim a direct implementation match. The required outcome is an authoritative inventory model, not a blind port.
- **Dependencies / links:** REC-006 (snapshot freshness), REC-010/011 (death/reconnect lifecycle), REC-026 (death event lifecycle), REC-036–039 (corpse loot and inventory bookkeeping), REC-044–048 (ownership/identification), REC-049/050 (use accounting), and all survival/restock consumers.

## REC-052 — Multi-use consumable charge exhaustion is not reset for the next copy in a stack

- **Severity / class:** HIGH; consumable quantity/charge accounting and survival-resource availability.
- **Status:** PRESENT by source inspection for all three inspected multi-use executors; whether live inventory permits multiple identical charged items to be represented as one stack is not verified.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `supplies.py` SHA `df4180b20a84519dbde9cd8e9041ac2211f58c88`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`.
- **Exact anchors:** `supplies.py::verify_consumable_from_lines()` lines 1159–1177 derives `uses` from the number of recognized spell/effect lines and stores that as the consumable's charge count. `use_consumable()` lines 1797–1806 decrements `uses` while positive, then when it reaches zero decrements `count` through `db.decrement_consumable()`. The same pattern appears in `use_identify_book()` lines 1894–1903 and `use_recall_book()` lines 1986–1995. `db.py::decrement_consumable()` lines 11387–11399 decrements only `count`; it does not reset `uses`. `db.py::upsert_consumable()` lines 11247–11358 stores one `uses` value per `item_key` row, not per physical copy/stack unit.
- **Observed behavior:** `uses` is a mutable remaining-charge field shared by every copy represented by one `item_key` row. When a multi-use item reaches zero charges, the executor decrements the stack count but leaves `uses` at zero. If `count` remains greater than zero, the next physical copy is still represented by `uses=0`; the executor's `int(item.get("uses") or 1)` expression then treats zero as one for the next call, and immediately decrements the stack count again rather than allowing that copy its full charge count. The same defect exists in generic potion/scroll use and both book-specific executors. A subsequent successful verification/upsert can reset `uses`, but ordinary consumption of an already-owned second copy does not.
- **Root cause:** the data model stores per-copy charge capacity and remaining charges in one row-level mutable field without preserving the immutable maximum-charge value or resetting remaining charges when a stack unit is consumed. `decrement_consumable()` has no concept of per-unit charge lifecycle.
- **Failure chain:** identify/inspect establishes a multi-charge item with `uses=N` and `count=M` → first copy is used N times → `uses` reaches zero → count decrements to M-1 but uses remains zero → next copy is selected with zero stored charges → `or 1` fallback makes it appear to have one remaining use → next use consumes the entire copy immediately → later copies can be incorrectly exhausted one command at a time. This can cause the bot to undercount effective potion, scroll, or recall-book capacity and make poor emergency-resource decisions.
- **Required repair:** represent immutable `max_uses_per_item` separately from mutable `remaining_uses`, and make charge state explicitly per physical item/stack unit. At minimum, when a verified use exhausts one unit and `count` remains positive, atomically decrement `count` and reset `remaining_uses` to the verified maximum for the next unit. Do not infer a maximum from a depleted zero value. Preserve different charge counts for distinct item variants and avoid resetting on ambiguous/unverified uses (REC-049/050). If game inventory exposes per-item stacks or charge counts, reconcile against that evidence; otherwise mark the next unit's charge count as an evidence-based default and retain uncertainty where its charge capacity is unknown. Apply the same shared accounting primitive to `use_consumable()`, `use_identify_book()`, and `use_recall_book()` rather than maintaining three divergent implementations.
- **Acceptance criteria:** with `count=2` and verified `max_uses_per_item=3`, three confirmed uses leave `count=1` and next-copy remaining uses reset to 3; the next three confirmed uses leave `count=0`; no copy is lost early; one-use items retain existing behavior; ambiguous/failed use never consumes a charge; reconnect and replay do not reset or double-spend charges; all three executor paths use the same tested transition.
- **Regression tests:** (1) generic potion stack count 2, three charges each; (2) generic scroll stack count 2, three charges each; (3) identify-book stack count 2; (4) recall-book stack count 2; (5) exact transition on final charge; (6) third copy after second copy; (7) single-use item count 2; (8) ambiguous output does not spend a charge; (9) transport timeout after dispatch remains pending/unknown rather than spending twice; (10) DB restart between final charge and next copy; (11) repeated/replayed success event is idempotent; (12) verification/upsert refreshes maximum charges without corrupting remaining charges on already-owned copies.
- **Verification:** source inspection only; no tests run; no live stack/charge behavior verified. Confirm with captured game inventory and item-inspection output whether multiple identical multi-use copies can coexist in a counted stack and whether each copy shares the same maximum charge count.
- **Cartobot (3):** no direct equivalent multi-use consumable ledger was established in this pass; do not port a guessed implementation.
- **Dependencies / links:** REC-048 (identification must not increase owned quantity), REC-049/050 (only verified consumption may spend a charge), REC-051 (authoritative ownership/count reconciliation), plus survival and recovery consumers of potion/scroll/book stock.

## REC-053 — Recall-book use decrements stock without checking for a refusal or a usable response

- **Severity / class:** HIGH; recall availability accounting and death/recovery safety.
- **Status:** PRESENT by source inspection. Whether the live server can return an empty or unrecognized non-consumption response with a successful transport outcome is not verified.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `supplies.py` SHA `df4180b20a84519dbde9cd8e9041ac2211f58c88`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`.
- **Exact anchors:** `supplies.py::use_recall_book()` lines 1923–2005 sends the configured `read`/`recite` command and checks only the `TOO_COMPLEX_RE` case plus `res.outcome != 'ok'`. Unlike `use_consumable()` and `use_identify_book()`, it has no `CONSUMABLE_PERM_REJECT_RE` or `CONSUMABLE_NOEFFECT_RE` checks and no `joined.strip()` non-empty-response guard before charge/count decrement. After an `ok` outcome it updates `uses` or calls `db.decrement_consumable()` at approximately lines 1986–1995. `db.py::decrement_consumable()` lines 11387–11399 mutates the local count directly.
- **Observed behavior:** any recall-book command result with transport outcome `ok` that is not classified as `TOO_COMPLEX` proceeds to spend a charge, including an empty response or an unrecognized in-game refusal. The method then reports `used=True`. The generic and identify-book executors explicitly reject empty responses; the recall-book executor does not. This is a code-path inconsistency, not proof that a particular live server response triggers it.
- **Root cause:** the recall-book executor has a weaker success predicate than the other consumable executors and treats transport success as sufficient evidence of in-game recall-book use. It also does not share a centralized consumption-confirmation/accounting primitive.
- **Failure chain:** recovery/planner selects a recall book as a fallback → command is dispatched → transport reports `ok` despite no usable/positive response or an unrecognized refusal → local `uses`/`count` is decremented → the book may still exist in inventory, but the next recovery decision believes recall stock is lower or absent → emergency recovery may choose a worse route or fail to use the available recall option.
- **Required repair:** route recall-book use through the same shared evidence-based consumption result classifier required by REC-049/050. Until positive, verb-specific DoD success patterns are established, treat empty, ambiguous, or unrecognized output as `consumption_unknown` and do not decrement stock; request a fresh inventory/ownership reconciliation where safe. Add explicit refusal/no-effect checks and an empty-output guard immediately, but do not mistake a negative-pattern allowlist for a final positive-success grammar. Ensure `used=True` means the in-game effect/consumption was confirmed, not merely that the transport accepted the command. Coordinate with REC-052 so charge and stack transitions are atomic and shared.
- **Acceptance criteria:** empty output never spends a recall-book charge; known refusal/no-effect output never spends; transport failure never spends; recognized positive recall output spends exactly one charge; ambiguous output preserves the prior count while marking use state uncertain; duplicate response replay cannot spend twice; `used=True` is returned only for confirmed use; recovery planner can still use a book whose count remains unconfirmed rather than falsely declaring it exhausted.
- **Regression tests:** (1) `outcome=ok`, empty lines; (2) unrecognized non-empty refusal; (3) known permanent refusal; (4) known no-effect response; (5) too-complex response; (6) positive `read` success; (7) positive `recite` success; (8) transport failure; (9) timeout after dispatch; (10) duplicate success event; (11) multi-use recall book final charge and next-copy reset; (12) DB restart with pending/unknown consumption; (13) recovery planner behavior when recall stock is uncertain.
- **Verification:** source inspection only; no tests run; no live recall-book output captured.
- **Cartobot (3):** no equivalent recall-book inventory ledger established in this pass; do not claim a direct port.
- **Dependencies / links:** REC-049/050 (positive consumption evidence), REC-051 (authoritative ownership reconciliation), REC-052 (multi-use charge lifecycle), REC-018/026 (verified recall/death lifecycle), and corpse-recovery safety decisions.

## REC-057 — Stock summary counts consumables that are not currently usable

- **Severity / class:** HIGH; resource planning and survival-stock correctness.
- **Status:** PRESENT by source inspection. The actual impact depends on the rows and character state in the live DB; no live stock state was inspected.
- **Source snapshot:** `work/cartobot-fast-track-2027-01-01`; `supplies.py` SHA `df4180b20a84519dbde9cd8e9041ac2211f58c88`; `db.py` SHA `514f0b9e89ec5066079beefc85b4627c4f10242e`.
- **Exact anchors:** `supplies.py::current_stock_summary()` around lines 2030–2055 obtains `db.get_all_consumables(include_empty=False)`, excludes some Order-only and scroll-Intelligence cases, then adds each row's full `count` to the healing/mana_restore/buff total. It does not call `classify_consumable_safety()` or `_eligible_consumables()`, and does not filter `identified`, `needs_verification`, permanent per-character rejection/block records, or other non-scroll usability conditions. `db.py::get_all_consumables()` around lines 11620–11635 filters only by `count > 0` when `include_empty=False`, with no identified/verification filter. `supplies.py::needs_restock()` consumes this summary directly to calculate deficits around lines 2057–2075. By contrast, `_eligible_consumables()` around lines 1484–1520 uses the safety classifier and rejects candidates for which `usable` is false.
- **Observed behavior:** any positive-count row in a tracked role is included in stock totals unless it is Order-restricted for a non-member or a scroll currently blocked by the Intelligence check. An unverified, unidentified, unknown-safety, harmful/blocked, or otherwise unusable potion can therefore satisfy the stock target in the planner even though the use selector will reject it.
- **Root cause:** stock planning uses a physical-row/count aggregation rather than a character-specific usable-stock calculation. The planner's stock eligibility policy is weaker than the consumption policy, so the two subsystems disagree about what “stock available” means.
- **Failure chain:** unusable row has count > 0 → `current_stock_summary()` counts it → `needs_restock()` understates or eliminates the role deficit → no usable replacement is acquired → combat/survival selection filters the row out → character has less usable stock than planner believes and may enter danger without a usable consumable.
- **Required repair:** maintain separate quantities for physical/observed stock and currently usable stock. Compute the target deficit from usable stock using the same character-specific safety, identification, verification, Order, item-level, Intelligence, and permanent-block predicates used by consumption. Do not delete or overwrite physical stock merely because an item is temporarily unusable; report the exclusion reason and allow eligibility to be reevaluated when character state changes. Recompute immediately before a restock action.
- **Interactions:** REC-048 (identification must not create owned quantity), REC-049–REC-053 (verified consumption and charge accounting), REC-054 (order-storage acquisition confirmation), REC-055 (restock candidate safety), REC-056 (quantity fulfilment), and REC-051 (inventory snapshot reconciliation). This finding is specifically the planner's stock-total calculation, not an acquisition or consumption mutation.
- **Acceptance criteria:** unknown/unidentified/unverified items do not satisfy usable-stock targets; harmful and permanently blocked items do not satisfy them; conditional items count only when all current conditions are met; eligible verified stock counts once according to the defined unit/charge policy; Order and scroll Intelligence restrictions remain enforced; temporary ineligibility does not erase physical ownership; planner and use selector produce consistent eligibility decisions and diagnostic reasons.
- **Regression tests:** (1) positive-count unidentified potion excluded from usable stock; (2) `needs_verification=True` excluded; (3) unknown-safety item excluded; (4) harmful/permanently blocked item excluded; (5) Order-only item excluded for non-member and counted for eligible member; (6) scroll above current Intelligence requirement excluded; (7) conditional item counts only when satisfied; (8) eligible identified potion/scroll counts; (9) temporary block clears and stock becomes eligible without reacquisition; (10) planner reports a deficit when only unusable stock exists; (11) `current_stock_summary()` and `_eligible_consumables()` agree on eligible item keys; (12) physical-stock reporting remains distinct from usable-stock totals.
- **Verification:** source inspection only; no tests run and no live DB/inventory inspected.
- **Hydrogen disposition:** not implemented or independently verified. Record implementation commit, test output, and any captured game evidence here when available.
