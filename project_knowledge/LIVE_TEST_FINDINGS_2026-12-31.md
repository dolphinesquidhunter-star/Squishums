# Live BotBrain Test Findings — 2026-12-31

This register records actual live MUD evidence separately from offline tests. Findings remain open until the stated fix is exercised on the exact current head and the result is captured.

## Test environment and evidence

- Repository: `dolphinesquidhunter-star/Squishums`
- Test branch: `diagnostics/live-telnet-probe-20261230`
- Server: `tdod.org:4000`
- Runner: GitHub Actions, repository `BotBrain` + `DevTelnetResearchSession` + `TelnetLineClient`
- Transport path: `CommandGate`; enforced minimum interval: 2.0 seconds
- Character: `Testi` (test-only character)
- First successful authenticated inspection run: [Actions run 52901853682](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52901853682)
- Successful report artifact: `18302514374` (downloaded and inspected)
- The artifact database is an isolated CI database, not the user's operational database.

## Findings

| ID | Severity | Finding / evidence | Fix or disposition | Status |
|---|---|---|---|---|
| LIVE-001 | Test harness / high | Initial login was rejected with `Already playing... Kicking off old connection.` because the character still had an active session. The runner nevertheless exited 0, making an authentication failure look green. | `scripts/run_live_brain_test.py` now exits nonzero unless authentication and the inspection phase complete. Commit `4bdf0aec0dd8ed588510851b12dce55e9ee7e6ad`. A subsequent login succeeded. | FIXED; successful login verified |
| LIVE-002 | Runtime integration / high | Prompt VNUM was not visible in the earlier test. After the prompt was adjusted, the live prompt `[38/38hp 106/106m 110/110mv Room: <#1730> ] >` was parsed and persisted as `room_vnum=1730`. However, the first test DB had no room row and did not populate `room_title` or `room_area`. | The runner now invokes `WorldMapper.sync_current_room()` using the area parsed from the live `where` response, and records the resulting room row/state. Commits `ff02e9d111fe9f57cffdc24b971c27473adc71ee` and `9c45e5a91295ff849d878a87b568c93dd345975b`. | IMPLEMENTED; live verification pending |
| LIVE-003 | Command discovery / medium | Live `time` caused `weather` to be blocked as redundant. Decision trace: `blocked_redundant`, reason `No new info expected for 'weather' ... unchanged world_meta state`. The two commands return different information. | Split `time` and `weather` into independent semantic query families in `dod_bot_pkg/live_intelligence.py` (commit `a662fce4b2301c0d494ac6c03397de99907b6f82`). Added regression test `test_time_and_weather_queries_are_not_cross_suppressed` (commit `9167f9705e616cf510431b1e9028b25253788c0c`). | FIX IMPLEMENTED; CI/live verification pending |
| LIVE-004 | Command catalogue / medium | Server `commands` output advertises `balance`, but issuing `balance` returned `huh?` and CommandGate recorded `failed` / `Huh?`. | Do not assume the bare command is usable. Acquire `help balance` and related bank/economy help through the full HLIST/HELP crawl before deciding whether syntax, permission, or server implementation is the cause. | OPEN; evidence acquisition in progress |
| LIVE-005 | Data acquisition / high | First CI DB had 0 `rooms`, 0 `help_topics`, and 0 `hlist_manifest` rows. The 19-command inspection alone is not a knowledge bootstrap. | Live runner now performs current-room mapping and a complete `hlist`/help crawl through level 115, with the workflow timeout extended to 60 minutes. Commit `ff02e9d111fe9f57cffdc24b971c27473adc71ee`; timeout change `e2c182bb4f64089b280f054e14a60444e3772330`. | IMPLEMENTED; full crawl pending |
| LIVE-006 | Database integrity / pass | First successful live capture: SQLite `PRAGMA integrity_check=ok`; `PRAGMA foreign_key_check` returned zero violations. Captured 18 command responses, 429 raw log rows, 22 decision traces, and 639 Telnet capture events (final DB row counts after close: 646 events and 23 decision traces). | Keep integrity and FK checks in every run. | LIVE VERIFIED for this isolated test DB |
| LIVE-007 | Autonomy / critical | Direct Telnet research phase is explicitly prevented from starting the normal autonomous loop; `BotBrain.start_autonomous_if_ready()` blocks `dev_telnet_research`. The CI runner also uses a fresh isolated DB, not the missing populated operational DB. Thus successful direct Telnet inspection does not prove autonomous gameplay. | After full help acquisition, capture persistent-knowledge readiness and a planner decision. Full live autonomous execution still requires the intended Mudlet bridge/runtime and the populated operational DB; do not mark autonomy verified from inspection-only evidence. | OPEN / BLOCKED |

## Verified live baseline

The successful first expanded inspection authenticated Testi and returned live responses for:
`score`, `look`, `where`, `quests`, `exits`, `affected`, `commands`, `areas`, `inventory`, `equipment`, `worth`, `time`, `slist`, `statreport`, `who`, `group`, and `deities`.
`weather` was blocked by the defect recorded in LIVE-003; `balance` returned `huh?` as recorded in LIVE-004.

Character state at the time of capture:
- Testi, level 2, Angel, Eladrin
- HP 38/38, mana 106/106, move 110/110
- Prompt room VNUM 1730
- Inventory empty, equipment empty, 5 copper
- Quest: Kill Yigos in Hobgoblin Keep, incomplete
- Room title and area were not yet populated by the first inspection-only run.

## Verification rules

- A successful Actions job is not a pass unless the report confirms authentication and the required test phase.
- Every command outcome, including blocked, failed, and unknown responses, remains evidence.
- Live observations, offline replay, and inferred facts remain separately labeled.
- Do not mark autonomous play, progression, combat, economy, death/recovery, or remort as live-verified until the real BotBrain execution path demonstrates them.


## Starter chest and equipment findings — user-provided identify evidence

The starter chest is **renewable** and reports four copies of each stock item. It must not be modeled as a finite chest and must not require an empty response before progression. The user supplied identify-spell facts for all 13 item types, including the iron bracer.

| ID | Severity | Finding / evidence | Repair committed | Verification |
|---|---|---|---|---|
| LIVE-008 | Critical / progression | The chest is renewable. Empty-state logic is semantically wrong and can keep the planner revisiting room 1731. | Existing branch logic now records `starter_chest_processed` and a renewable-stock snapshot when a populated stock listing is observed; planner uses that state to route onward to Gurg's smithy. | Offline regression exists; latest live retest pending. |
| LIVE-009 | High / false positive | `run_starter_chest_step` treated any CommandGate `outcome == "ok"` as successful pickup, even when the MUD replied with a refusal. It then attempted to wear an item that was never acquired. | Require explicit positive pickup text (`you get`, `you take`, `you pick up`, or `you retrieve`) before recording an item in `items_taken` or attempting wear. Commit `5a887de10db16d573bd8782914c8bfa8c2221c41`. | New refusal regression committed; CI run not yet returned. |
| LIVE-010 | High / knowledge use | Chest entries were inserted as unidentified placeholders even though identify facts were supplied. This prevented the scoring system from using AC, wear slots, stat bonuses, and movement/save effects. | Persist the supplied identify facts on the canonical item record, including armor class, wear slot, weight, level, constitution/intelligence/wisdom/movement/save-vs-spell modifiers and special properties. Commits `90cc8a4b72f1dd1ce017205303329e5397a8178a`, `51aa3d43d7d4035cc0a5ba6b418c67b5269aeda8`. | Added per-item database assertions for all 13 supplied items; CI run pending. |
| LIVE-011 | High / runtime integration | The chest routine returned the MUD equipment listing but did not reconcile the observed loadout into the persistent `equipped_gear` table. Planner could therefore continue to believe slots were empty or score against stale equipment. | Reconcile the authoritative equipment listing, score matched known items, persist equipped slots, and clear stale slots absent from the live listing. Commit `b85f621b8056709b6ea8a400b85408e8d4b5f907`. | Added persistent-slot assertions; CI/live verification pending. |

### Supplied starter item facts captured

- Armor: leather leggings (legs, AC 2); leather belt (waist, AC 2, constitution +1); necklace of protection (neck, AC 2); medallion of defense (neck, AC 2); leather gloves (hands, AC 2); plain basinet (head, AC 2, intelligence +1); fine fur cloak (about, AC 1); soft leather boots (feet, AC 3, moves +100); bracelet of defense (wrist, AC 2); iron breastplate (body, AC 2); Visor of Hilorex (eyes, AC 2, intelligence +1, wisdom +1).
- Light: Eye of Hilorex (save vs spell -1).
- All supplied items are level 1. The belt, basinet, boots and visor have magic properties; the Eye of Hilorex glows and is magical.
- All listed weights and zero values are preserved in the identify-facts mapping.

The supplied identify data is treated as explicit user-provided source evidence, not as a live server observation. Live inventory/equipment responses must still confirm what Testi actually acquires and wears.

| LIVE-012 | High / scoring | Initial identify-fact ingestion used the label `armor`, while `score_item` recognizes `armor class` / `ac`; armor-class bonuses would therefore be stored but contribute zero to item scores. The spell-save modifier was stored but not scored. | Changed the persisted label to `armor class` and added a defensive spell-save scoring term. Commits `c343bf1adf59b63de9c476fd6c4766ce10bcce3f` and `3f29399d5e8b95dbb801c357103c6529345f06e6`. | Regression assertions added; CI/live verification pending. |

| LIVE-013 | Medium / reference completeness | The 13th renewable starter-chest item, an iron bracer, was present in the existing fixture but its identify facts were missing from the seeded catalogue. | Added user-supplied wrist-slot, weight 2, level 1, AC 2, no-special-properties facts and expanded the item-level regression fixture to 13 items. Commits `fa374efc6fb827e24194af0d7c5c5edbaf5eb204` and `d16d43d22f28521136d3af7d6ec3b9e332ec5048`. | Automated test execution pending. |
| LIVE-014 | High / CI execution | The live workflow had only `workflow_dispatch` and `push` triggers. Repository connector commits produced no observed push runs, leaving new repairs unexecuted. | Added a `pull_request` trigger for relevant code/test/workflow changes so PR synchronize events can start the live batch. Commit `b4d2674221a48d7a9c21c63c63970d7e46dd7675`. | Awaiting a PR-triggered run; no run is claimed yet. |


| LIVE-015 | High / knowledge integrity | Starter identify ingestion used `INSERT OR IGNORE` against `item_stats`, whose uniqueness key includes the value. If an item already had a stale value for the same stat label, the authoritative identify fact was added alongside it instead of replacing it; scoring could then consume contradictory facts. | `persist_starter_identify_facts` now deletes prior stat rows for the canonical starter item and inserts the complete authoritative fact set. Added a regression that seeds contradictory AC/constitution values and asserts they are replaced. Commits `619aa90b41159c234ac78ea62e1587a6cf94988b` and `3807ac8a5b99b3515c556a3db26444368565febd`. | Code/test committed; execution pending. |

### CI harness correction

The live workflow had duplicate `paths:` keys under `pull_request`. GitHub recorded run 64 as failed with zero jobs, so none of the intended live tests executed. Removed the duplicate key in commit `4841e34b344fee41393e9f045b95093315c94cfc`. Subsequent commits have not yet produced a new Actions run; no verification is claimed.


## LIVE-016 — Renewable chest could permanently block smithy progression

**Observed in source audit (2026-12-31):** The orchestrator only advanced from room 1731 when `starter_chest_empty_verified` became true. The chest is renewable and reports four of each item, so a successful contents-processing pass explicitly leaves that flag false. The bot therefore repeated the chest routine and could never satisfy the smithy gate in room 1732.

**Repair:** Orchestrator progression now keys off `starter_chest_processed` (with the prior empty-verification flag retained as backward compatibility). A successfully processed renewable stock snapshot unlocks the smithy path without waiting for an impossible empty response.

**Regression coverage:** Added an orchestrator test that places the character in room 1732 with `starter_chest_processed=true` and `starter_chest_empty_verified=false`, then asserts the smithy action is selected. Commits: `3423703d1a667fa85f0dd41a1afc4276150d5ceb` and `309c5aa944384e4b0584fd869cf2f9109819a6b1`.

**Live status:** This source-level defect is repaired, but the new regression test and live gameplay still require a completed GitHub Actions run and artifact inspection.


## LIVE-017 — Live test run canceled before execution

**Evidence:** GitHub Actions run 52908702297 (Live BotBrain Telnet Test, run #77) is `completed/cancelled` and contains zero jobs. No Testi commands were executed by this attempt. The two older queued runs #83 and #202 are now terminal failures, not active blockers.

**Action:** A new commit to this branch records this event and triggers a fresh live workflow attempt. The next run must be inspected for job assignment, successful Testi authentication, command transcript, starter-chest pickup/wear results, smithy progression, and autonomous-loop execution. No live pass is claimed until those artifacts are inspected.

**Status:** RE-LAUNCH TRIGGERED; live execution pending.


---

## LIVE checkpoint — 2026-12-31: starter armor progress, repairs, and remaining blockers

This checkpoint supersedes the earlier “pending” notes where the later commits or runs below provide newer evidence. It deliberately separates operator-visible observations, artifact-backed live facts, source repairs, and automated test status.

### Current live run and observed progress

- Current live run at checkpoint creation: [Actions run #96 / 52912486025](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52912486025), commit `8bee052175025fa295e7d8eb8a896af4108eb4b9`.
- Job `163813152825` had completed checkout and Python setup and was still inside `Run BotBrain Telnet live diagnostic`. No report artifact had been published at the last status poll.
- **Operator-visible observation:** the user reports that Testi now appears to be retrieving and equipping armor. This is meaningful progress and is recorded as an operator-observed live signal, not yet as artifact-verified equipment state. Upgrade this finding only after the live report/SQLite artifact confirms the MUD's equipment listing, persisted equipment slots, and inventory delta.
- The current #96 checkout predates the 180-second starter-chest timeout repair described below. Do not assume that run includes that repair.

### Prior live failure evidence

[Earlier live run #45 / 52905195008](https://github.com/dolphinesquidhunter-star/Squishums/actions/runs/52905195008) ran on stale commit `12500cc87fdfb4fb1d6410592edcc5657f55ef9a`. Its second attempt was eventually cancelled to release the exclusive character-session lock; the available artifact `18307580861` is from an earlier attempt, not the cancelled second attempt.

The recovered earlier live evidence recorded Testi at level 2, 2,000/4,000 XP, room 1730, 38/38 HP, 106/106 mana, and 110/110 movement. The transcript contained some successful pickup/wear replies, including leather gloves and a medallion, but the stored final character/equipment state did not retain the expected full starter loadout. It also contained malformed stack-handling actions such as `get (5) chest` and `wear (5)`. Those are stale-code observations; the suffix-count parser repair below addresses that specific parsing defect.

### Repairs now present on this checkpoint branch

The repair branch is `diagnostics/chest-timeout-repair-20261231`, based on the single-session workflow changes at `8bee052`. Its current validation head at checkpoint time is `2271148f1b2a15f5d2ccb007d029c52fa0c45db6`.

| Repair | Implementation / commit | Current verification |
|---|---|---|
| Parse stack suffixes such as `leather leggings (5)` as count=5 plus canonical item name, not as part of the keyword. | `c69d70b` and parser regression `67c03b4`. | Regression committed; full CI result still required. |
| Treat the starter chest as renewable; completing a stock inspection sets `starter_chest_processed` and unlocks smithy progression without waiting for an empty chest. | `3423703`, regression `309c5aa`, ledger `c352bc0`. | Source and regression committed; live progression still required. |
| Replace stale starter identify stat rows rather than allowing contradictory AC/stat values to coexist. | `619aa90`, regression `3807ac8`. | Source and regression committed; full CI result still required. |
| Start BotBrain gameplay before the unrestricted HLIST crawl, then defer the bulk crawl until after the gameplay window. | `8d3ee52`. | Present in #96 checkout; #96 artifact still pending. |
| Reconcile room title/area from an explicitly observed Academy room description when the prompt/map parser has not produced a usable title. The existing VNUM is preserved rather than fabricated. | `7eec0a4`. | Source committed; live bootstrap recognition still needs artifact verification. |
| Verify Gurg weapon wield attempts using the authoritative `equipment` listing even when the wield command is classified as a refusal. | `637681c`. | Source committed; requires regression/full-suite and live verification. |
| Deduplicate starter-weapon records by character, class, and weapon name when bootstrap and equipment reconciliation observe the same weapon. | `f7df2de`. | Source committed; requires regression/full-suite verification. |
| Give the 13-item chest routine enough time under the live runner's enforced two-second command spacing. The old 45-second timeout was demonstrably too short: 13 GETs plus 13 WEARs alone require more than 50 seconds, before look/equipment verification and keyword fallbacks. | `90a55428` changes `starter_chest` timeout to at least 180 seconds; `72eb9cf` adds a timeout regression assertion; `2271148` enables exhaustive validation on this branch. | Validation run #94 is queued; no pass claimed yet. |
| Prevent review/pull-request workflow events from opening competing live MUD sessions; let the newest pushed live run supersede an older stale one. | `8bee052` updates live workflow triggers/concurrency. | #45 was released and #96 started. Continue enforcing one live character session at a time. |

The latest checkpoint branch commits are:
- `90a55428f521afaf1f84e582b125e9a8231ee041` — chest timeout repair.
- `72eb9cf99ddccd909e3ab68a256d13c854914bc5` — chest timeout regression.
- `2271148f1b2a15f5d2ccb007d029c52fa0c45db6` — include this branch in exhaustive validation triggers.

### Automated validation status and unresolved test defects

The full Python suite on the earlier `c69d70b` head ran 579 tests and reported **5 failures and 1 error**. Two test defects were corrected afterward:
- Undefined `r2` binding in the second chest-run assertion: fixed in `a049f69`.
- Bootstrap report assertion expecting the obsolete “skipped: no item data” text after identify facts are now seeded: updated in `3200d19`.

The following issues from that suite still require explicit retest and, where they persist, repair:
1. **RECLASSIFIED / test fixed:** The RECALL restart test expected one row but correctly received two different immutable bodies (the stale repository copy and the live server response). The table has `UNIQUE(primary_keyword, body_sha256)`; retaining distinct hashes is intended. Test now asserts that both versions survive restart in commit `6408e1d`.
2. **SOURCE REPAIR COMMITTED / retest pending:** The Gurg test observed a fourth `say I need a weapon` after bootstrap had already completed the smithy step. The opportunistic starter-room fallback now defers when `starter_smithy` is already done (commit `56d3666`), with an explicit no-fourth-request regression in `6f25329`.
3. **SOURCE REPAIR COMMITTED / retest pending:** The smithy equipment-verification test previously failed because the code skipped the `equipment` query after a rejected `wield`; source repair `637681c` addresses this.
4. **SOURCE REPAIR COMMITTED / retest pending:** The simulated fresh-start test found three Warrior starter-weapon rows instead of one; source repair `f7df2de` adds deduplication.
5. **RECLASSIFIED / test fixed:** The starter-chest test ran the chest routine twice and observed `times_seen=2`, but expected 1. Since `times_seen` counts observations and the renewable chest was actually inspected twice, the source behavior is correct. The test now asserts two observations for all 13 items (commit `ab2a96b`).

The latest exhaustive validation run on the main diagnostic branch (#93 / `52912275069`, SHA `7eec0a4`) was still running its Python suite at the last poll. The chest-timeout repair branch's validation run #94 / `52912886723` was queued at checkpoint time. Neither is a pass until the completed job log and uploaded evidence are inspected.

### Remaining runtime blockers and acceptance gates

1. **Confirm the armor progress in authoritative evidence.** Obtain #96's report and database, then compare pre/post inventory, live `equipment` output, and persisted `equipped_gear`. A successful `wear` transport response alone is not sufficient.
2. **Run the chest timeout repair on the live character.** #96 uses the earlier 45-second timeout. The 180-second repair must be incorporated into a subsequent serialized live run; do not start a competing Telnet login.
3. **Verify the full starter route.** Establish that Testi moves from the Magical Room through the Avatar to the chest, processes the renewable chest, reaches Gurg's Smithy, obtains a class-appropriate starter weapon, and verifies it in the equipment listing. A “move_to_smithy: done” marker is not proof unless room title/description is actually the smithy.
4. **Verify leveling rather than merely an active loop.** Require positive XP delta, kill/combat records, and preferably a level transition, with no repeated no-op/maintenance command flood. Track HP/mana/movement recovery, food/light, death/corpse recovery, and command pacing.
5. **Verify persistence and learning.** Confirm room/map state, item stats, item restrictions, equipment, lessons, help/world knowledge, and decisions persist across a BotBrain restart and are subsequently used by the planner.
6. **Finish the HLIST/HELP acquisition and semantic validation.** The deferred crawl must complete or report exact gaps; verify the new knowledge is retrievable by the runtime decision components, not merely stored in tables.
7. **Close the remaining CI failures.** Run all 579+ Python tests, offline closed-loop replay, web-workbench tests, TypeScript lint/type checks, and production build on the repair head. Record exact totals and failure output.

### Acceptance status

- Starter armor retrieval/equipping: **operator reports visible progress; artifact confirmation pending**.
- Renewable chest processing and smithy transition: **code repair committed; live verification pending**.
- Starter weapon and verified wield: **code repairs committed; live verification pending**.
- Leveling/combat/autonomous progression: **not yet live-verified**.
- Database integrity: prior isolated live DB passed integrity and FK checks; repeat on the current completed run.
- Fully cohesive autonomous play: **OPEN — do not mark Issue #2 or autonomous-play acceptance complete yet**.



## LIVE-018 — Mandatory return to Avatar before leaving the starter sanctuary

**User-defined gameplay requirement (2026-12-31):** After collecting and verifying armor, the character must reach Gurg in the Smithy, ask for a starter weapon, acquire it, wield it, and confirm the authoritative `equipment` output. The character must then backtrack from the Smithy southwest to the renewable chest room and southwest again to the named Avatar of Hilorex. Only after that room is confirmed should bootstrap finalize and normal leveling begin. From the Avatar, the bot must use the exit actually reported by the room (the existing test fixture names it `north`, colloquially the upward exit), then continue west into the mob-bearing western wing; it must search/consider the local mobs, select a safe level-appropriate target, and fight only after leaving the protected sanctuary.

**Source gap found:** The prior bootstrap ended directly after Gurg/recall/practice and marked `bootstrap_done` without an explicit return to the Avatar. Normal hunting could then start from the Smithy and rely on whatever partial map edges happened to be present. This did not encode the user's required, deterministic starter departure.

**Repair:** Added a resumable `return_to_avatar` bootstrap step immediately after `starter_smithy`. It accepts only the named Avatar room, moves southwest from a verified Smithy to a verified chest room, then southwest to a verified Avatar, and records both moves and the final room. Bootstrap finalization now requires this step and rechecks that the current room is still the Avatar. The step is available to `should_run()` for a geared low-level character, so the bootstrap cannot silently stop between Gurg and the return route.

**Regression fixture:** Expanded the end-to-end starter progression fixture to include Avatar -> north/upward exit -> Outer Courtyard -> west -> Western Wing with an orc thief. It asserts weapon wield occurs before the two southwest backtrack moves, that the return step ends at Avatar, then north precedes west and west precedes the first kill. The prior independent autonomous hunting pipeline test also enforces no attacks in the safe room and navigation via north then west.

**Commits on `diagnostics/chest-timeout-repair-20261231`:**
- `b61b28a851fa821bed240d7f2450e5ade347157d` — add return-to-Avatar bootstrap step.
- `fbe7e85748ba14930d2cf134548dbb293a60018b` — require Avatar verification during finalization.
- `5f9a01f8e4de453365ac037778eb82527b32bb1c` — extend starter progression fixture to verify southwest/southwest/north/west and hunt.
- `8473962ee075b2cf6c8e5a9249d72db7fcef0dfe` — handle resuming from the chest by stopping as soon as Avatar is verified.

**Status:** Implemented with regression coverage committed; automated execution and live Testi verification are pending. The current live run #96 checked out the earlier `8bee052` commit and therefore does not contain this new return step. The next serialized live run must be on this repair branch/head and show the actual room names/exits, backtrack commands, Avatar arrival, upward exit, westward movement, mob discovery, and first successful kill. Do not count a simulated fixture as live proof.


## LIVE-019 — Latest full-suite failure triage and correction

**Evidence:** Earlier exhaustive validation run #93 / `52912275069` (commit `7eec0a4`) executed 580 Python tests in 464.756 seconds and reported three failures. Its web-workbench job passed server tests, TypeScript checks, and production build.

| Failure in run #93 | Root cause | Disposition |
|---|---|---|
| `test_full_phase1_research_reconnect_crawl_experiment_and_phase2_lockout` expected one RECALL archive row after restart, but two were present. | Two distinct bodies were deliberately archived: the stale repository body and the new live body. Both must survive; identical bodies are already deduplicated by `UNIQUE(primary_keyword, body_sha256)`. | Test corrected to require both distinct versions after restart in `6408e1d`. |
| `test_naked_lv1_in_hilorex_abbr_exits_sync_room_and_gurg_gt_45s_retry` observed four `say I need a weapon` commands instead of three. | Bootstrap and the opportunistic starter-room fallback could both call Gurg. | Source guard `56d3666` makes the opportunistic path defer after the bootstrap smithy step is done; regression added in `6f25329`. Verify in the latest full suite. |
| `test_starter_chest_takes_one_each_max_3_kw_handles_dual_slots_and_restrictions` expected `times_seen=1` after invoking the chest routine twice, but observed 2. | `times_seen` increments on each observation. The test deliberately ran two separate chest looks; this was correct observation telemetry, not duplicate physical stock. | Test corrected to require `times_seen=2` for each of the 13 items in `ab2a96b`. |

**Validation sequence:**
- Run #97 / `52913417132` is testing the pre-Avatar-return repair head `6408e1de`; it must complete to establish whether the Gurg guard and archive assertion work.
- Run #102 / `52913860742` is queued behind #97 and validates the return-to-Avatar route implementation and the two-observation assertion.
- Do not call the route test or any of these repairs validated until the corresponding full-suite output has completed successfully.


## LIVE-020 — Level-5 autonomous acceptance runner

The fixed 15-minute run was not a level-progression test: it could expire or move into the HLIST crawl without reaching the requested level. The live runner now monitors the persisted character state until one of three explicit outcomes: the target level is observed, autonomous commands/decisions remain inactive for 15 minutes, or the four-hour hard cap is reached. It captures periodic room/level/XP/command/decision/combat snapshots. It does not send gameplay commands; the real BotBrain orchestrator remains the sole command producer.

When the runner observes level 5, it issues one independent `score` refresh on the same authenticated session and requires the parsed server SCORE response to confirm level 5. Only then is the test marked `level_target_reached`. HLIST crawling is deferred until after that acceptance gate, so it cannot consume the character's progression window. Failure to reach level 5 produces `level_target_not_reached` and uploads the diagnostic report/database instead of passing because the loop merely ran.

The live Actions job timeout is raised to six hours (four-hour monitored progression window plus startup and post-target crawl headroom). The previous stale run on `8bee052` is superseded by the new target-level run; the workflow remains serialized to one MUD character session. Exhaustive validation also cancels stale test runs so the latest repair head receives the full suite.

New deterministic monitor coverage:
- Reaches the requested target only after the fake live state advances.
- Reports the hard duration cap without inventing progression.
- Identifies an autonomous no-command/no-decision idle loop after the configured idle timeout.

The current live acceptance run must show all of the following from a real Testi session: starter armor in the equipment listing; Gurg's weapon in inventory and then the wield slot; verified southwest/southwest return to the Avatar; the observed upward exit followed by westward travel into the mob area; safe target discovery/consideration; combat/kill and positive XP evidence; and finally an independent SCORE response at level 5. A simulated fixture, planner target, command acknowledgement, or level field without SCORE verification does not pass this gate.


## LIVE-022 — Room-level safe Keep frontier was suppressed by area-wide mob average

**Live evidence:** Testi live run #102 / Actions run 53083281003 / artifact 18377969464 (commit dd7cfcf8) confirms the first half of the route repair. Testi authenticated at level 2, reached Gurg, received a gleaming mace, verified it in the wield slot, returned southwest twice to #1716 Underground Hideout, moved up to #1713 Hidden Tunnel, and west to #1605 Southeast Outer Courtyard. The saved command trace and bootstrap rows record those successful movements and equipment verification. However, the run produced zero kills and zero XP and ended at level 2.

**Root cause from the report, SQLite, Cartobot data and planner:** At #1605 the mapper recorded unexplored live exits. Cartobot has a safe west edge from #1605 to #1604 Southern Outer Courtyard, and a north edge to #1606 Northeast Outer Courtyard whose flags explicitly say danger. The planner's local Keep frontier test called AreaReadiness.evaluate_area_for_mapping("Hobgoblin Keep"); the area row carries avg_mob_level=11 even though the Keep's recommended range is 1–5. At level 2, the area-wide readiness function therefore labelled the entire area unsafe and suppressed the local frontier. Generic low-coverage ranking then chose the remote Abandoned City of Calis instead of following the safe western courtyard.

**Repair in this commit:** Added _find_local_starter_cartobot_frontier() to TaskPlanner. It queries the unified local+Cartobot topology, evaluates each candidate room's own danger/aggro/trap/healer/no-fight flags and recommended minimum, requires a short reachable path, and checks every path destination for room-level danger. It does not use the area's average mob rating as a blanket rejection for this corridor. The local planner returns a room-targeted path to the nearest safe unvisited Keep frontier before generic remote-area ranking. The dangerous #1606 north branch is explicitly rejected. Live look/mob parsing and the existing consider/exclusion/combat gates remain the authority before any attack.

**Required retest:** A regression constructs the exact #1605 state with #1604 safe-west and #1606 danger-north while a fake area-readiness gate reports the entire area unsafe. It requires the planner to choose west to #1604 and never #1606. The next live Testi run must confirm the westward move, inspect the new room, consider an actually observed safe mob, record a kill/positive XP, and continue progressing. Level 5 is still not live-verified; do not close the overall acceptance item.


## LIVE-023 — A safe local mob must outrank remote bottleneck relocation

**Code-path finding from the LIVE-022 repair:** The planner's current-room mob selector ran after the bottleneck zone-estimation branch. Even after safe Cartobot frontier exploration found a room with a live-observed eligible mob, a bottleneck estimate could still redirect the bot to a remote area before selecting the mob in front of it.

**Repair:** The starter Keep branch now ranks and returns a safe live-observed local mob before invoking remote bottleneck/zone relocation. The planned action is the existing pick-and-hunt operation; the orchestrator remains responsible for live target picking, consider checks, deity/alignment gates, and combat execution.

**Regression:** The room-frontier test now uses a fake learning model that strongly recommends Abandoned City of Calis. It first requires travel west from #1605 to safe room #1604, then injects a live-observed orc thief into #1604 and requires the planner to choose the local mob with action pick_and_hunt and never query the remote bottleneck estimate. This tests both halves of the progression loop: explore a safe mapped room, then hunt a live-observed safe mob there.


## LIVE-024 — Legacy Keep-frontier regression still modeled the retired north/west route

The partial Python evidence from exhaustive validation run #114 / artifact 18378744447 showed test_11_low_level_keep_frontier_precedes_remote_zone_relocation erroring. The old fixture began in fictional Avatar room #1730, moved north to #1607, and expected the old explore action. The live route is now grounded at #1605 Southeast Outer Courtyard, with safe west edge #1604 and danger-flagged north edge #1606.

The fixture is replaced with the actual Cartobot topology, a level-2 equipped character, and an area-readiness double that deliberately marks the whole Keep unsafe due its average mob level. Acceptance requires a room-level safe route west to #1604, rejects #1606, and verifies that the remote-zone fallback is not called. This resolves a stale test model; it does not claim a live kill or level-up.
