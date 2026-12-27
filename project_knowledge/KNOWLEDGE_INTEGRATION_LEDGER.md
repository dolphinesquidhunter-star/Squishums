# Knowledge-to-Code-to-Execution Ledger

This is the canonical index connecting source evidence to working behavior. Expand it as every source is processed. Do not mark an item complete merely because it exists in a file, database, or function.

## Status vocabulary
`UNPROCESSED` · `UNDERSTOOD` · `AWAITING_CLARIFICATION` · `REPRESENTED` · `INTEGRATED` · `EXERCISED` · `OFFLINE_VERIFIED` · `LIVE_VERIFIED` · `IRRELEVANT_WITH_REASON` · `CONFLICTING` · `UNSAFE_TO_AUTOMATE`

## Required record fields
| Field | Required content |
|---|---|
| Evidence ID | Stable source identifier |
| Source | Exact filename/source and version/hash |
| Location | Exact line range, record key, or log sequence |
| Context | Character/class/level/room/activity/resources where known |
| Evidence class | Live, help-documented, user-reported, inferred, conflicting |
| Mechanic/behavior | Normalized description |
| Cartobot behavior | Source location and observed logic, or N/A with reason |
| Squishums ingestion | Parser/importer and result |
| Storage | Database table/key/schema or reason not stored |
| Retrieval | Runtime knowledge query/consumer |
| Decision path | Planner/decision function and prerequisites |
| Execution | CommandGate and command path |
| Outcome | Response parser, state delta, and verification |
| Test | Reproducible scenario and result |
| Status | One status from the vocabulary above |
| Gaps/next action | Exact missing link or next verification |

## Initial known issues to reconcile
| Area | Previously observed lead | Required proof |
|---|---|---|
| Slist parsing | Real GPTR2 output may not match parser regex; current/max/MinPos may be lost | Parse real fixture and enforce MinPos/style through actual brain |
| Food priority | Survival logic reportedly tries class food creation before Avatar/shop sources | Brain selects safe nearby food source without unnecessary mana use |
| Consumables | Some selection paths reportedly allow unverified items | Unknown/conflicting/fatal items blocked across all use paths |
| Equipment | Scoring reportedly favors individual items without complete set optimization | Evaluate legal full sets and slot conflicts |
| Character profiles | Prime-stat profiles reportedly disagree across modules | One authoritative profile reconciled with help |
| Currency | 500 versus 1,000 copper per platinum discrepancy | Resolve with authoritative evidence and regression |
| Economy | Sales may be assumed successful without confirming item removal/currency credit | Verify transaction outcome and merchant constraints |
| Runtime integration | Component tests may not establish end-to-end behavior | Evidence-derived scenarios through actual brain path |

Record total source lines/records and processed ranges for each artifact. Track unprocessed, failed-to-parse, duplicate, conflicting, and unresolved material. Include sources judged irrelevant with a reason. Do not fabricate line references or claim full coverage prematurely.

## Verified Integration Ledger Additions (Current Workspace Snapshot)
| Evidence ID | Source & Location | Mechanic / Behavior | Squishums Integration & Storage | Brain / Execution Path & Verification | Status | Gaps / Next Action |
|---|---|---|---|---|---|---|
| `cb_disk_8544_deltas` | `/cartobot/dodbot.py` (`8,544`L) & `/cartobot/README.md` (`1,667`L) | Poison DoT ticks while sleeping, `warmup` 4h skill & cooldown expiry, SMAUG `pcdata->killed` ring `max(2, min(25, (level+3)*25//100))`, negative `(hit+dam)` weapon block, fig food | `cartobot_importer.py` v2.2 `supplement_sections_from_disk_cartobot()`; stored in `knowledge_claims`, `cartobot_*` | `combat.py`, `survival.py`, `skills.py`, `hunting.py`, `equipment.py`; verified via `tests/test_master_reconciliation_regressions.py` & `tests/test_cartobot_assimilation.py` | `OFFLINE_VERIFIED` | Live verification against `tdod.org:4000` |
| `quest_visit_unreachable` | `dod_bot_pkg/quests.py:4114-4127`, `dod_bot_pkg/orchestrator.py` | Unmapped `visit_location` quest with `dest_keys=[]` & destination hint must fail as `visit_destination_unreachable` (`needs_review=True`), not auto-complete | Updated in `quests.py` + `orchestrator.py`; outcome recorded in `lessons` table | `BotOrchestrator.step_once()` + `ActivePlaySupervisor.lessons`; verified in `tests/test_master_reconciliation_regressions.py` | `OFFLINE_VERIFIED` | Live quest-run observation |
| `lv5_quest_reward_gate` | `dod_bot_pkg/planner.py:597-638`, `dod_bot_pkg/equipment.py:2949-2956` | Catalog quest reward goals blocked when `suggested_level > char_lvl`, `needs_review`, or `!puzzle_solvable` | `_quest_reward_goal_matches` & `evaluate_gear_run` query `quest_catalog` + `quests` | `TaskPlanner` & `BotOrchestrator`; verified in `tests/test_master_reconciliation_regressions.py` & `tests/test_quest_priority` | `OFFLINE_VERIFIED` | Live progression from Lv5+ |
| `ops_workbench_bridge` | `server.ts`, `serverOps.ts`, `src/App.tsx`, `src/components/CredentialsAndLiveView.tsx`, `dod_bot_pkg/verify_launcher.py`, `*.bat` | Operational launcher, optional `DOD_BRIDGE_TOKEN`, non-mutating status/diagnostics, emergency `#botstop`, Chromium-verified workbench | `dod_profiles.json` + local `dod_master.db` (`PRAGMA quick_check` read-only) | `tests/serverOps.test.ts` + Chromium Playwright UI verification | `OFFLINE_VERIFIED` | Live Mudlet 5.0.2 + user credentials (`dod_local_credentials.json`) |
| `currency_500cp_per_pp` | `dod_bot_pkg/supplies.py:78`, `ladder.py:135`, `parser.py:676`, `equipment.py:4063` | Unified `1 platinum = 500 copper` conversion across buying, quoting, parsing, and coin exchange | Shared conversion helpers + shop pricing | `normalize_currency_to_copper`, `plan_coin_conversion`, `plan_lost_corpse_regear`; verified in `tests/test_master_reconciliation_regressions.py` | `OFFLINE_VERIFIED` | Live `worth` / `score` check on `tdod.org:4000` |
| `kzi_corpse_recall_cleric_food` | `kzi.txt:1-673`, `survival.py`, `orchestrator.py`, `planner.py`, `ladder.py` | Clear expired/unrecoverable `corpse_recovery` + persist `regear_plan`; detect bare `recall` menu (`plain_recall_sets_point_only`) + fall back to `word of recall`; credit OOC Cleric heals; strip `(Magical)` on `create food` + stow on full pack | `corpse_recovery`, `regear_plan`, `plain_recall_sets_point_only` KV + `lessons` table | `BotOrchestrator`, `TaskPlanner`, `SurvivalPlanner`, `AreaLadderManager`; verified via `replay_sim.py` Scenario 12 + `tests/test_master_reconciliation_regressions.py` | `OFFLINE_VERIFIED` | Live Mudlet Cleric verification |
| `kzi_parser_and_mudlet_dedup` | `kzi.txt:150-320`, `2026-12-20#23-05-18.txt:163`, `parser.py`, `mudlet_map.py` | Parse `<383/383 276/276m ...> [day]`, `No cantrip or skill affects you.`, recall menu lines, weather transitions, `No help on that word.`, `Config which option?`, status lines; deduplicate `#1716` Mudlet conflict logs | `StreamParser` regexes + `MudletMapBuilder._reported_title_conflicts` | `StreamParser.feed_line` + `MudletMapBuilder.build_operations`; verified in `tests/test_master_reconciliation_regressions.py` | `OFFLINE_VERIFIED` | Live Mudlet reconnect check |
| `ll_rest_heal_death_vnum_sync` | `LL.txt:680-725,1651-1825`, `live_intelligence.py`, `orchestrator.py`, `survival.py`, `brain.py`, `combat.py`, `parser.py` | Prevent `stalled_objective:rest` & <50% HP explore/recall; stand before OOC heal + re-parse retried vitals; detect sprawl/too-relaxed resting, bleeding ticks, and ankheg flee acid blast; sync `room_vnum`->`room_key` & preserve death room against `#1730` soul pull | `StreamParser`, `character_state.position`, `corpse_recovery` KV, `resolve_room_for_vnum` | `BotBrain`, `BotOrchestrator`, `SurvivalPlanner`, `CombatEngine`, `LiveIntelligence`; verified in `tests/test_ll_death_chain_and_world_hygiene.py` | `OFFLINE_VERIFIED` | Live Mudlet resting/combat heal verification |
| `world_intel_ladder_db_hygiene` | `world_intelligence.py`, `ladder.py`, `area_readiness.py`, `db.py`, `bosses.py`, `orchestrator.py` | Keep Chronicle area `min_level=None`; exclude `Test`/`Kill %` quests from `area_ladder`; scrub prose mobs (`mobs.name`), polluted rooms & bogus ladder rows; gate `Becklineon Castle` `< Lv35`; fallback `relocate_zone` to `travel_to_destination`; rate-limit boss warnings | `BotDatabase.cleanup_polluted_records`, `world_knowledge`, `area_ladder` | `WorldIntelligenceEngine`, `AreaLadderManager`, `AreaReadinessManager`, `BossEngine`, `BotOrchestrator`; verified in `tests/test_ll_death_chain_and_world_hygiene.py` | `OFFLINE_VERIFIED` | Live Chronicle/ferry traversal check |
| `cartobot3_precedence_and_slist_preload` | `cartobot_importer.py`, `brain.py:1759`, `2026-12-20#23-05-18.txt:1-1672` | Prefer `cartobot-src (3).zip` first when present; explicitly record its absence on disk (`absent_on_disk_using_fallback`) & hash `/cartobot/dodbot.py` + `README.md`; idempotently preload all 13 DoD class `slist` tables on startup | `cartobot_bundle_import_ledger` (`cartobot_3_present`, `effective_source_hash`), `slist_capture_import_ledger`, `skills` table | `BotBrain.assimilate_repository_knowledge()`, `resolve_cartobot_bundle_path()`; verified in `tests/test_knowledge_assimilation_fixes.py` | `OFFLINE_VERIFIED` | Blocked for `Cartobot (3)` binary itself until supplied on disk |
| `light_train_burst_favor_align_stepaway` | `survival.py`, `equipment.py`, `skills.py`, `bosses.py`, `combat.py`, `hunting.py`, `planner.py` | Protect permanent light (`Eye of Hilorex`) from burnable `torch`; `HELP TRAIN` disabled pre-gate; `HIT_MARGIN = 2.5` lethal burst check; favor hysteresis (`tolerated -> liked`) + `prefer_easy` routing; alignment `150/220` soft/max & unknown-mob guard; `step_away_after_flee()` before recall scrolls & no scroll in combat | `stat_training_disabled`, `favor_farming`, `last_fled_from_room_key`, `alignment_rules`, `boss_fights` | `SurvivalPlanner`, `EquipmentManager`, `SkillsManager`, `BossEngine`, `CombatEngine`, `HuntingManager`, `TaskPlanner`; verified in `tests/test_knowledge_assimilation_fixes.py` | `OFFLINE_VERIFIED` | Live `tdod.org:4000` validation |
| `cb_disk_9139_l80_mechanics` | `/cartobot/dodbot.py` (`9,139`L), `/cartobot/README.md` (`1,769`L), `cartobot-src (1).zip` (`f882d7c0...`) | Stomach cap (`48`, `210s` decay, `280s` meal block, `60s` refusal backoff), combat potion stomach refusal -> `flee` without decrementing count, scroll/potion food exclusion, DoD wear tags + numbered dual-copy blacksmith repair & `repair_severe` boss gate, `warmup` `cramps` active vs `warm_off` disambiguation, `"not ready to go"` refusal vs ambient fighting line, `xp_compute` taper, Daikomu `#27509` & L80 survey claims | `cartobot_importer.py` v2.3 (`knowledge_claims`, `stomach_state`, `damaged_worn_items`, `worn_item_copies`, `repair_severe`, `skills:warmup_active`, `skills:warmup_off`, `skills:warmup_max_hp`) | `SurvivalPlanner`, `SuppliesManager`, `CombatEngine`, `EquipmentManager`, `AreaLadderManager`, `BossEngine`, `SkillsManager`, `HuntingManager`, `CommandGate`; verified via `tests/test_knowledge_assimilation_fixes.py` (`test_10`–`test_14`) | `OFFLINE_VERIFIED` | Live L62–L80 validation on `tdod.org:4000`; `Cartobot (3)` absent on disk |
