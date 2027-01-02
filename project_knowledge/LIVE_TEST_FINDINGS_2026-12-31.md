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
