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
