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
  - **Sprint 1–5 Knowledge Assimilation & Audit Gap Closures (`2026-12-26`)**:
    - **`Cartobot (3)` Blocker (`BLOCKED` / fallback `OFFLINE_VERIFIED`)**: `resolve_cartobot_bundle_path()` & `cartobot_3_source_status()` (`dod_bot_pkg/cartobot_importer.py`) prioritize `cartobot-src (3).zip` first when supplied; on disk `cartobot-src (3).zip` is **absent** (`cartobot_3_status="absent_on_disk_using_fallback"`), so `/cartobot/dodbot.py` (`8,544`L), `/cartobot/README.md` (`1,667`L), and `cartobot_source_bundle_1__4dd07eea.txt` are used as fallbacks.
    - **All 13 DoD Classes `slist` Preloading, Light Protection, `HELP TRAIN` Pre-Gate, `HIT_MARGIN = 2.5`, Favor Hysteresis, Alignment `150/220` Guard, Post-Flee Step-Away & Lv `1 -> 100 -> dualclass` Checkpoints**: `OFFLINE_VERIFIED` via `tests/test_knowledge_assimilation_fixes.py` (`9` tests in that snapshot).
    - **Dec 26 Cartobot L62 → L80 `9,139`L Assimilation & Regression Verification (`2026-12-26`, `OFFLINE_VERIFIED`)**:
      - Assimilated `/cartobot/dodbot.py` (`9,139`L), `/cartobot/README.md` (`1,769`L), and `cartobot/cartobot-src (1).zip` (`f882d7c0...`) in `cartobot_bundle_importer_v2.3` (with `Cartobot (3)` explicitly recorded as absent on disk / fallback active) and verified stomach cap (`48` / `210s` / `280s` / `60s`), combat potion stomach refusal -> flee without decrementing count, scroll/potion food false-positive exclusion, DoD wear tags & numbered dual-slot blacksmith repair + `repair_severe` boss gate, `warmup` `cramps` disambiguation (`skills:warmup_active` + `skills:warmup_off`), `"not ready to go"` refusal vs ambient fighting line, and SMAUG `xp_compute` taper (`test_10`–`test_14`).
      - **Observed Post-Code-Edit Totals**: `540` Python `unittest` tests passed (`0` failures, `0` errors) across all `82` `tests/test_*.py` files (`[a-c]*`: `188`, `[d-n]*`: `144`, `[o-z]*`: `208`, including `14/14` in `tests/test_knowledge_assimilation_fixes.py`), `12/12` `replay_sim.py` scenarios (`50` checks pass, `0` fail), and `4/4` `tests/serverOps.test.ts` tests.
    - **Live Gameplay & Credentials Blocker (`BLOCKED`)**: `dod_local_credentials.json` is intentionally absent on disk; live login, live Mudlet 5.0.2 execution, live combat, and live Lv `1 -> 100 -> dualclass` remain unverified live.

## Issue #2 — phase 1 branch work (CI-verified 2026-12-29)

- Working branch: `issue-2/phase1-replay-accounting`, based on the then-current `main` after Cartobot archive commit `93c1fae94b405bc1115a656bde8e291fb1010bb9`.
- Ported direction-aware transcript ingestion/replay and unique wrapped-help-topic normalization from the unmerged, older-base PR #3.
- Added `scripts/build_evidence_inventory.py` and focused tests. The inventory covers tracked gameplay/help captures, Cartobot source/document/archive files, AISTUDIO captures/reports, project context, verification artifacts, and the dated Cartobot website data/map archive. It reports exact SHA-256, byte size, and file-type-appropriate evidence-unit counts.
- Added `.github/workflows/issue-2-evidence-checks.yml` to run the inventory and focused regressions on pushes to this branch and publish the inventory JSON as an artifact. Actions run #43 (`52455414788`) succeeded on code commit `53cca5867a935c2eb81a327fc99fef80c35a3310`: 6 log-classifier tests, 8 inventory/disposition tests, 12 replay/simulation tests, 10 help-import/regression tests passed; `compileall` passed. The classifier processed 22,694 logical lines across seven logs, detected 123 explicit command echoes (all had response lines), and retained 13,319 inbound lines as unpaired.
- Inventory artifact `issue-2-evidence-inventory` (run #43, artifact `18116997224`) contains 243 files and 71,583 tracked file units plus 5 external discussion units: **71,588 total units**, 0 parse failures, and no tracked database file. Classified-log artifact: `issue-2-classified-logs` (artifact `18117955565`). Source accounting is **0/71,588 (0.0%) semantically dispositioned** until ranges are entered in `project_knowledge/EVIDENCE_DISPOSITIONS.jsonl`; this is a conservative baseline, not a claim that prior subsets were never reviewed.
- Functional integration is **unmeasured** because the useful-evidence denominator has not been established. The disposition ledger supports exact non-overlapping source ranges, stale-hash checks, required provenance/runtime-consumer/test references, and separate offline/live verification fields. Previously reported HLIST topic coverage (816/816) and parser/planner replay counts remain subset-specific historical results.
- Live verification remains **BLOCKED / not attempted by this branch**. No credentials are present in the tracked repository and no live game action is authorized or needed for these offline changes.
- Remaining issue #2 acceptance work includes semantic disposition of every inventoried unit, full source-specific command/response reconstruction, end-to-end brain-path replay for eligible evidence, per-claim runtime traceability, regression closure, and separately authorized live verification where possible.
