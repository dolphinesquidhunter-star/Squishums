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
  - **Local Runtime Enforcement, Quest Broadcast Lifecycle & Shop Confirmation Hardening (`2026-12-31`, `OFFLINE_VERIFIED`)**:
    - **Standalone Knowledge Database (`dod_master.db`)**: Built cleanly via `python3 scripts/build_master_db.py --no-backup` (`32,796,672` bytes, `sha256: 64e65a4561499a2134bcdc6193afd4c08995a193b6a9ad0f5821707001abceb5`, `148/148` expected schema tables, `154` total tables, `quick_check=ok`, `integrity_check=ok`). `BotBrain.verify_local_runtime_db(fail_if_unpopulated=True)` passes all readiness thresholds (`skills=1394`, `13` classes, `help_topics=816`, `help_entry_archive=815`, `hlist_manifest=816`, `command_capabilities=311`, `areas=155`, `items=641`, `quest_catalog=70`, `cartobot_areas=46`, `cartobot_rooms=2587`, `cartobot_exits=6524`, `cartobot_mobs=888`, `cartobot_items=737`, `cartobot_repository_records=5992`, `knowledge_claims=2038`, `world_knowledge_entries=2901`, `squishums_search_documents=11632`, `squishums_query_templates=5`, `map_svg=46`, `map_dot=15`, `screenshot=124`).
    - **Local-Only Runtime & Fail-Closed Guard**: `cartobot_sync_enabled=False` by default, runtime player seeding and bundle assimilation are skipped on populated DBs, `assimilate_repository_knowledge()` is deprecated at runtime, and missing/corrupt/schema-broken/unpopulated DBs fail closed (`--require-populated-db`).
    - **Public Quest Broadcast & Turn-In Lifecycle**: `StreamParser`, `BotBrain.on_incoming_line`, `BotDatabase` (`quest_announcements`, `quests.quest_stage`), and `QuestManager` parse tagged/untagged broadcasts while ignoring chat/tell/say chatter, handle broadcasts during combat and `_PendingCapture`, reconcile XP/glory/QP/gold idempotently, and block bare acknowledgment/`thank you` turn-in false completions as well as multi-step `turn_in` fall-through back to combat/`get`. Exact live `tdod.org:4000` quest broadcast format remains **UNKNOWN** (`public_quest_announcement_unverified_format`, awaiting live capture).
    - **Unified Shop Purchase Confirmation**: `supplies.py`, `survival.py`, and `ladder.py` aligned with `equipment.py` to require `SHOP_BUY_CONFIRM_RE` and `not SHOP_BUY_REFUSE_RE` before debiting currency or granting consumables/light/supplies.
    - **Observed Post-Edit Verification Totals (`2026-12-31`)**: `580` Python `unittest` tests passed (`0` failures, `0` errors) across all `test_*.py` files (`[a-c]*`: `194`, `[d-n]*`: `164`, `[o-z]*`: `222`, including `tests/test_local_runtime_enforcement.py` `6/6`, `tests/test_quest_broadcast_and_turnin.py` `5/5`, and updated `tests/test_gear_bank_survival_upgrades.py`), `python3 -m compileall -q dod_bot_pkg scripts tests` clean, `python3 -m dod_bot_pkg.replay_sim` `12/12` scenarios (`50` checks pass, `0` fail), and `npx --yes tsx --test tests/serverOps.test.ts` `6/6` pass.
