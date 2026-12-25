# Verification Status — Evidence Required

## Status categories
- **LIVE VERIFIED:** demonstrated in the actual game through the intended runtime.
- **OFFLINE VERIFIED:** passed faithful offline/integration scenarios; not proven live.
- **IMPLEMENTED, UNVERIFIED:** code exists but behavior has not been adequately exercised.
- **PARTIAL:** some prerequisites or paths work; gaps remain.
- **UNKNOWN / BLOCKED:** evidence is insufficient or environment prevents verification.

## Historical project reports (not current guarantees)
Prior handovers reported 443, 453, and later 454 Python unittest passes at different points; TypeScript `tsc --noEmit` and production build passed in one reported state; Cartobot import snapshots included 37 areas, 2,291 rooms, 5,858 exits, approximately 997 mobs, and 601 items; a research character Kaelindra (Half-elf Ranger) was level 2 with 2,000 XP in Hobgoblin Keep room 1731; local BotBrain/Mudlet bridge connectivity was reported working; earlier cloud-side live Telnet attempts were blocked by network access limitations. These are historical reports. Re-run relevant tests on the current commit.

## Verification matrix
| Capability | Existing evidence | Current status in this handover | Required next proof |
|---|---|---|---|
| Character creation | Historical tests and source leads | UNKNOWN | Inspect current tests and logs |
| Slist/MinPos | Real capture exists; parser integration needs proof | PARTIAL/UNKNOWN | Parse and exercise actual brain |
| Food/survival | Failure scenario reported | PARTIAL | Verify source priority and outcome |
| Consumable safety | Unsafe selection paths reported | UNKNOWN | Enforce universal safety gate |
| Equipment optimization | Individual-stat scoring reported | UNKNOWN | Full legal-set comparison |
| Combat | Historical tests reported | UNKNOWN | End-to-end safe target test |
| Quests/progression | Historical tests/logs exist | UNKNOWN | Longitudinal progression proof |
| Economy | Currency/shop discrepancies reported | UNKNOWN | Verify worth/score and sale outcome |
| Corpse recovery | Conflicting help evidence | UNKNOWN | Use natural-death logs only |

Attach exact commit SHA, test commands, pass/fail totals, and evidence references to each update. Separate manual live actions from autonomous live behavior. Offline success never implies live success. Do not claim level-100 capability without demonstrated evidence.

## Current Verification Snapshot (Non-Git Container Workspace)
- **Live Server Connection Audit (`PARTIAL / BLOCKED`)**:
  - Passive read-only Telnet check (`capture_passive_telnet_banner("tdod.org", 4000, db=brain.db)`) **succeeded** (`1,716` bytes / `30` lines captured, `commands_sent=0`).
  - Live `BotBrain` login & `CommandGate` command/response cycle (`check_dev_research_readiness(BotBrain(cfg))`) is **blocked** with `ready=False, reason='missing_credentials'` because `dod_local_credentials.json` is intentionally absent (and never fabricated), and no local Mudlet 5.0.2 runtime exists in this Linux container. Live gameplay, live death/corpse recovery, and full Lv1→Lv100→remort progression remain unverified live.
- **Verified Capabilities (Offline Test Suites & Replay Sandbox — 2026-12-22)**:
  - **Full Python Test Suite (`2026-12-25` pre-existing + new fixes)**: `526` `unittest` tests passed (`0` failures) across all `81` `tests/test_*.py` files (`468` fast + `58` slow, including `6` new brain-level tests in `tests/test_ll_death_chain_and_world_hygiene.py`).
  - **Offline Telnet Replay & Closed-Loop Simulation (`python3 -m dod_bot_pkg.replay_sim`)**: `12/12` scenarios PASS (`50` checks pass, `0` fail; includes Scenario 12 `loriska_kzi_cleric_recovery`).
  - **Operational Workbench & Launcher API (`npx --yes tsx --test tests/serverOps.test.ts`)**: `4/4` tests pass (`DOD_BRIDGE_TOKEN` optional, CSRF, non-mutating DB/process checks, secret redaction, asset sync).
  - **Slist / MinPos & Class Isolation**: `OFFLINE_VERIFIED` via `tests/test_parser.py`, `tests/test_crawler.py`, and `tests/test_master_reconciliation_regressions.py`.
  - **Food / Survival, Poison Wake, Corpse Recovery, Recall Menu & Cleric Heals**: `OFFLINE_VERIFIED` via `tests/test_survival.py`, `replay_sim.py` (`loriska_kzi_cleric_recovery`), `tests/test_master_reconciliation_regressions.py`, and `tests/test_ll_death_chain_and_world_hygiene.py`.
  - **Cartobot 8,544L Delta, Killtrack Parity, Quest Priority & Negative Weapon Filter**: `OFFLINE_VERIFIED` via `tests/test_cartobot_importer.py`, `tests/test_cartobot_assimilation.py`, `tests/test_quest_solver.py`, `tests/test_quest_unification.py`, and `tests/test_master_reconciliation_regressions.py`.
  - **Rest-Stall Guard, Stand-Before-Heal, Prompt VNUM Corpse Sync & DB/Ladder Hygiene**: `OFFLINE_VERIFIED` via `tests/test_ll_death_chain_and_world_hygiene.py` and `tests/test_crash_spinloop_and_crawler_fixes.py`.
