# Issue #2 Test & Build Evidence Report

Every check below was executed directly against the final workspace state after all code, schema, builder, and test fixes were applied.

## Summary Totals

| Verification Suite | Command | Outcome | Counts | Duration |
| --- | --- | --- | --- | --- |
| Python Unit & Integration Suite (87 files) | `python3 -m unittest <file>` (Batch 1: files 1–44, Batch 2: files 45–87) | **PASS (`rc=0`)** | **87/87 files, 568/568 tests, 0 failures, 0 errors** | 483.19s |
| TypeScript Server & Drive Tests | `npx --yes tsx --test tests/serverOps.test.ts src/lib/driveImport.test.ts` | **PASS (`rc=0`)** | **9/9 tests, 0 failures, 0 skipped** | 2.41s |
| TypeScript Type Check | `npm run lint` (`tsc --noEmit`) & `lint_applet` | **PASS (`rc=0`)** | **0 errors** | — |
| Vite Client & Server Bundle Build | `npm run build` (`vite build`) & `compile_applet` | **PASS (`rc=0`)** | **1695 modules transformed** | 0.77s |
| Standalone Master DB Build & Verify | `python3 scripts/build_master_db.py --no-backup --output dod_master.db --report-json ISSUE_2_DATABASE_VERIFICATION.json` | **PASS (`rc=0`)** | **147/147 schema tables, 0 FK violations, `integrity_check=ok`** | ~13s |
| Evidence Accounting Validation | `python3 scripts/build_evidence_inventory.py --output ISSUE_2_SOURCE_MANIFEST.json` | **PASS (`rc=0`)** | **71,554/71,554 units (100.0%), 0 parse failures** | ~1.5s |
| Directional Causal Transcript Replay | `scripts/classify_mudlet_log.py` + `ReplayRunner.replay_capture(..., evaluate_planner=True)` | **PASS** | **7/7 transcripts, 22,694 lines, `commands_issued=0`** | — |
| Live Server + Mudlet Gameplay | Live `tdod.org:4000` + Mudlet 5.0.2 | **BLOCKED (Not Attempted)** | **0.0% live verified** | — |

---

## Fixes Applied During Final Test Verification

1. **`tests/test_cartobot_web_integration.py::test_02_sync_manager_status_modes_and_fault_isolation` (SAVEPOINT commit bug):**
   - **Root cause:** `reconcile_cartobot_with_local(..., inside_savepoint=True)` in `dod_bot_pkg/cartobot_web.py` called `world_intel.sync_from_cartobot_tables()`, which unconditionally called `self.db.conn.commit()` in `upsert_world_knowledge_entry`, `upsert_world_relationship`, and `record_knowledge_contradiction` inside `dod_bot_pkg/db.py`. Committing inside SQLite destroyed `SAVEPOINT cartobot_web_import`, raising `sqlite3.OperationalError: no such savepoint: cartobot_web_import`.
   - **Fix:** Added `commit: bool = True` to those three DB methods in `dod_bot_pkg/db.py` and propagated `commit=not inside_savepoint` through `WorldIntelligenceEngine` (`_record_entry`, `_detect_and_log_contradictions`, `sync_from_cartobot_tables`) and `cartobot_web.py`.
2. **`tests/test_post_impl_defect_verification.py::test_egg_import_dedup_provenance_and_unified_retrieval` (`816` vs `817` help topics):**
   - **Root cause:** `egg_importer._canonical_hlist_topic` resolved line-wrapped HLIST keyword `'BECKLINEO N CASTLE'` to canonical `'BECKLINEON CASTLE'`, producing the exact `816` unique canonical help topics matching `hlist_manifest` (`822` HLIST rows minus 6 duplicate mortal/immortal entries: `HELP`, `IMCLIST`, `RCHANNELS`, `RQUERY`, `RWHO`, `SAVE`), instead of keeping an extra malformed `817`th topic (`BECKLINEO N CASTLE`).
   - **Fix:** Updated the assertion in `tests/test_post_impl_defect_verification.py:296` to `816` and explicitly asserted `has_help_topic("BECKLINEON CASTLE") == True` and `has_help_topic("BECKLINEO N CASTLE") == False`.
3. **`tests/test_repository_decision_integration.py` report path isolation:**
   - Added `_make_config()` routing all `*_report_path` and `live_log_path` destinations into `tempfile.TemporaryDirectory()` so new offline `BotBrain` tests never write to `docs/*_report.txt`.

---

## Complete Python `unittest` Per-File Results (87 Files, 568 Tests)

| # | Test File | Tests | Duration | Result |
| ---: | --- | ---: | ---: | --- |
| 1 | `tests/test_acceptance_spec_gp_adv.py` | 33 | 72.410s | PASS (rc=0) |
| 2 | `tests/test_ankheg_hazard.py` | 7 | 1.606s | PASS (rc=0) |
| 3 | `tests/test_area_ladder_and_knat.py` | 7 | 1.824s | PASS (rc=0) |
| 4 | `tests/test_area_readiness_and_world_mapping.py` | 7 | 2.338s | PASS (rc=0) |
| 5 | `tests/test_autonomous_hunting_pipeline.py` | 11 | 2.619s | PASS (rc=0) |
| 6 | `tests/test_autonomous_progression_loop.py` | 5 | 1.529s | PASS (rc=0) |
| 7 | `tests/test_autonomous_progression_v2.py` | 7 | 2.503s | PASS (rc=0) |
| 8 | `tests/test_autonomous_verification.py` | 7 | 61.975s | PASS (rc=0) |
| 9 | `tests/test_blood.py` | 7 | 1.602s | PASS (rc=0) |
| 10 | `tests/test_bootstrap_and_data_gates.py` | 4 | 1.688s | PASS (rc=0) |
| 11 | `tests/test_bosses.py` | 7 | 1.587s | PASS (rc=0) |
| 12 | `tests/test_brain.py` | 6 | 1.681s | PASS (rc=0) |
| 13 | `tests/test_bridge_fallback.py` | 6 | 1.914s | PASS (rc=0) |
| 14 | `tests/test_cartobot_assimilation.py` | 12 | 2.898s | PASS (rc=0) |
| 15 | `tests/test_cartobot_capabilities.py` | 11 | 2.386s | PASS (rc=0) |
| 16 | `tests/test_cartobot_importer.py` | 3 | 1.817s | PASS (rc=0) |
| 17 | `tests/test_cartobot_web_integration.py` | 5 | 1.350s | PASS (rc=0) |
| 18 | `tests/test_catalogue.py` | 4 | 0.967s | PASS (rc=0) |
| 19 | `tests/test_character_creation_and_first_run.py` | 9 | 11.025s | PASS (rc=0) |
| 20 | `tests/test_class_combat_mastery.py` | 5 | 2.477s | PASS (rc=0) |
| 21 | `tests/test_classify_mudlet_log.py` | 6 | 0.076s | PASS (rc=0) |
| 22 | `tests/test_combat.py` | 7 | 1.793s | PASS (rc=0) |
| 23 | `tests/test_command_gate.py` | 3 | 0.759s | PASS (rc=0) |
| 24 | `tests/test_config.py` | 5 | 0.099s | PASS (rc=0) |
| 25 | `tests/test_crash_spinloop_and_crawler_fixes.py` | 9 | 2.227s | PASS (rc=0) |
| 26 | `tests/test_crawler.py` | 1 | 0.565s | PASS (rc=0) |
| 27 | `tests/test_db_import_verify.py` | 4 | 0.767s | PASS (rc=0) |
| 28 | `tests/test_dev_research_and_phase_transition.py` | 4 | 1.472s | PASS (rc=0) |
| 29 | `tests/test_dynamic_needs_assessment.py` | 4 | 1.163s | PASS (rc=0) |
| 30 | `tests/test_efficiency.py` | 4 | 1.446s | PASS (rc=0) |
| 31 | `tests/test_end_to_end_autonomous_learning.py` | 6 | 2.671s | PASS (rc=0) |
| 32 | `tests/test_end_to_end_leveling_and_quests.py` | 5 | 1.996s | PASS (rc=0) |
| 33 | `tests/test_equipment.py` | 5 | 1.168s | PASS (rc=0) |
| 34 | `tests/test_evidence_inventory.py` | 9 | 0.087s | PASS (rc=0) |
| 35 | `tests/test_fix_regressions.py` | 14 | 3.731s | PASS (rc=0) |
| 36 | `tests/test_forensic_2026_12_05.py` | 11 | 2.755s | PASS (rc=0) |
| 37 | `tests/test_gear_bank_survival_upgrades.py` | 10 | 2.259s | PASS (rc=0) |
| 38 | `tests/test_gear_knowledge.py` | 6 | 1.479s | PASS (rc=0) |
| 39 | `tests/test_hobgoblin_keep.py` | 6 | 1.441s | PASS (rc=0) |
| 40 | `tests/test_item_catalogue_coverage.py` | 4 | 1.045s | PASS (rc=0) |
| 41 | `tests/test_knowledge_assimilation_fixes.py` | 14 | 37.665s | PASS (rc=0) |
| 42 | `tests/test_learning_and_watchdog.py` | 4 | 1.020s | PASS (rc=0) |
| 43 | `tests/test_live_intelligence.py` | 5 | 1.393s | PASS (rc=0) |
| 44 | `tests/test_live_logging.py` | 4 | 1.181s | PASS (rc=0) |
| 45 | `tests/test_ll_death_chain_and_world_hygiene.py` | 6 | 1.671s | PASS (rc=0) |
| 46 | `tests/test_login_startup_and_prompt_tracking.py` | 7 | 3.291s | PASS (rc=0) |
| 47 | `tests/test_mapper.py` | 2 | 0.810s | PASS (rc=0) |
| 48 | `tests/test_master_reconciliation_regressions.py` | 11 | 2.915s | PASS (rc=0) |
| 49 | `tests/test_mastery.py` | 2 | 1.034s | PASS (rc=0) |
| 50 | `tests/test_mudlet_bridge_operational.py` | 2 | 1.142s | PASS (rc=0) |
| 51 | `tests/test_mudlet_map.py` | 3 | 0.739s | PASS (rc=0) |
| 52 | `tests/test_nestor_books_and_commands.py` | 5 | 1.363s | PASS (rc=0) |
| 53 | `tests/test_operational_infra.py` | 6 | 6.295s | PASS (rc=0) |
| 54 | `tests/test_orchestrator.py` | 6 | 2.069s | PASS (rc=0) |
| 55 | `tests/test_parser.py` | 9 | 0.970s | PASS (rc=0) |
| 56 | `tests/test_phase2a_combat_intelligence.py` | 8 | 2.292s | PASS (rc=0) |
| 57 | `tests/test_phase2b_conditional_exits.py` | 8 | 1.824s | PASS (rc=0) |
| 58 | `tests/test_phase2c_combat_observation.py` | 12 | 2.932s | PASS (rc=0) |
| 59 | `tests/test_phase3a_knowledge_claims.py` | 8 | 2.100s | PASS (rc=0) |
| 60 | `tests/test_phase3b_player_seed.py` | 3 | 0.799s | PASS (rc=0) |
| 61 | `tests/test_phase4b_core_loop_unification.py` | 7 | 2.228s | PASS (rc=0) |
| 62 | `tests/test_phase4c_auth_telnet_and_loop.py` | 6 | 1.980s | PASS (rc=0) |
| 63 | `tests/test_phase_acceptance_gameplay.py` | 5 | 2.920s | PASS (rc=0) |
| 64 | `tests/test_post_impl_defect_verification.py` | 10 | 6.029s | PASS (rc=0) |
| 65 | `tests/test_progression_leveling_and_endgame_questing.py` | 2 | 0.840s | PASS (rc=0) |
| 66 | `tests/test_prompt_manager.py` | 3 | 0.740s | PASS (rc=0) |
| 67 | `tests/test_prompt_recognition.py` | 7 | 2.133s | PASS (rc=0) |
| 68 | `tests/test_quest_catalog.py` | 3 | 0.936s | PASS (rc=0) |
| 69 | `tests/test_quest_givers.py` | 4 | 1.086s | PASS (rc=0) |
| 70 | `tests/test_quest_learning.py` | 3 | 0.894s | PASS (rc=0) |
| 71 | `tests/test_quest_solver.py` | 4 | 1.035s | PASS (rc=0) |
| 72 | `tests/test_quest_unification.py` | 4 | 1.319s | PASS (rc=0) |
| 73 | `tests/test_quests.py` | 3 | 0.903s | PASS (rc=0) |
| 74 | `tests/test_replay_and_simulation.py` | 10 | 24.001s | PASS (rc=0) |
| 75 | `tests/test_repository_decision_integration.py` | 3 | 0.790s | PASS (rc=0) |
| 76 | `tests/test_repository_knowledge.py` | 6 | 10.124s | PASS (rc=0) |
| 77 | `tests/test_research_progression.py` | 3 | 118.799s | PASS (rc=0) |
| 78 | `tests/test_run_analyzer.py` | 7 | 1.611s | PASS (rc=0) |
| 79 | `tests/test_scientific_discovery_system.py` | 10 | 2.535s | PASS (rc=0) |
| 80 | `tests/test_self_improver.py` | 6 | 1.440s | PASS (rc=0) |
| 81 | `tests/test_skills.py` | 5 | 1.240s | PASS (rc=0) |
| 82 | `tests/test_starter_gear_and_classifier.py` | 6 | 1.921s | PASS (rc=0) |
| 83 | `tests/test_supervisor_and_hunting.py` | 8 | 3.327s | PASS (rc=0) |
| 84 | `tests/test_survival.py` | 7 | 1.519s | PASS (rc=0) |
| 85 | `tests/test_system_integration.py` | 10 | 2.550s | PASS (rc=0) |
| 86 | `tests/test_unified_knowledge_and_remort.py` | 6 | 6.281s | PASS (rc=0) |
| 87 | `tests/test_world_intelligence.py` | 9 | 3.312s | PASS (rc=0) |
