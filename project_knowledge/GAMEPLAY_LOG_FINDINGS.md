# Live Gameplay Log Findings

## Purpose
Use gameplay logs as executable evidence. Reconstruct each command/response sequence and the context before and after it. Do not treat logs as unstructured prose or merely import them as raw text.

## Known findings from prior review
- A level-5 Loriska Drow Cleric run in room #1716 showed hunger handling with no carried food and the Avatar nearby. The bot reported no viable food source and backed off hunger handling. This exposed a survival-source/priority failure.
- User clarification established that Yigos questing around levels 5–8 can be valid; the observed problem was quest stalling, not necessarily choosing a quest too early.
- A log showed mana changing from 146 to 121 during the hunger window, but the exact outbound command was not established. Do not attribute the mana loss to `create food` without correlating the command trace.
- The user previously observed the bot attempt unavailable directions and cast `create food` twice in another run. Reconstruct exact command/response evidence before attributing causes.
- Death/corpse recovery and other mechanics should be tested from existing logs first; do not require deliberate death or repeat a documented safe observation.

## Required processing
For every log: record filename/source ID/version/hash, total lines and processed ranges; reconstruct character/class/level/room/resources/inventory/equipment/current goal/world context; pair every outbound command with its response and state changes; identify successful/failed/rejected/repeated/resource-wasting/unsafe actions and unrecognized outcomes; identify what the bot knew at decision time; create a reproducible scenario through the real brain; record root cause, fix, regression result, and remaining live-verification need.

## Historical source references
Prior project context identified a Dec 5 gameplay log of approximately 9,777 lines and a GPT3 autonomous gameplay log of 112 lines, plus GPTR2 captures and verification reports. These are historical identifiers/counts; confirm current source availability and exact coverage. Do not assume they are the only logs.

A state delta without a correlated command is not proof of causation. A manually performed action is not proof of autonomous capability. A simulated scenario is not live verification.

## Measured Repository Logs & Verified Root-Cause Regressions
- **Measured Line Counts (`wc -l`)**: `GPT3.txt` (`112` lines), `GPTR.txt` (`242` lines), `GPTR2.txt` (`415` lines), `egg.txt` (`17,082` lines), `2026-12-20#23-05-18.txt` (`1,672` lines), `kzi.txt` (`673` lines).
- **Lv5 Unreachable `visit_location` False Completion (`dod_bot_pkg/quests.py`, `dod_bot_pkg/orchestrator.py`)**:
  - *Root Cause*: `QuestEngine._step_visit_location` evaluated `arrived = bool(cur_key and (not dest_keys or cur_key in dest_keys))`, which treated any unmapped quest destination (`dest_keys == set()` despite non-empty `room_hint`/`target_room`/`target_area`) as already arrived and completed!
  - *Fix*: When `dest_keys` is empty and a destination hint exists, mark the quest `needs_review` and return `outcome="visit_destination_unreachable"`, `executed=False`. `BotOrchestrator` now treats `executed=False`, `needs_review=True`, and `visit_destination_unreachable` as failure outcomes recorded in `ActivePlaySupervisor.lessons`.
  - *Verification*: Exercised end-to-end through `BotOrchestrator.step_once()` in `tests/test_master_reconciliation_regressions.py` (`OFFLINE_VERIFIED`).
- **Lv5 Quest Reward Hijack (`dod_bot_pkg/planner.py`, `dod_bot_pkg/equipment.py`)**:
  - *Fix*: `_quest_reward_goal_matches` and `evaluate_gear_run` exclude quests that are completed, abandoned, unsolvable, `needs_review`, or above the character's level (`suggested_level > char_lvl`). Verified through `TaskPlanner` & `BotOrchestrator` offline regressions.
- **Loriska Lv5 Cleric Loop & Recovery Regressions (`kzi.txt`, L1–673)**:
  - *Observed Trace*: Restored Lv5 Drow Cleric `Loriska` (`64/64hp 146/146m 240mv`, `#1730 Magical Room`, Hobgoblin Keep) had an expired `corpse_recovery` timer (`0s remaining`). `recover_corpse()` returned `expired` without clearing `corpse_recovery` or setting `recovered=False`, `orchestrator.py` logged `expired (ok)`, and `_run_no_task_recovery` repeatedly cycled `sync`/`explore`/`look`/`recall`, where bare `recall` (`kzi.txt:283-287`) only printed `Possible recall locations:` / `Recall point set to: Hilorex`. Meanwhile `assess_needs` ignored usable Cleric heal spells (`cure light` 21%, `cure serious` 19%, `146` mana), `#1716` Mudlet title warnings re-logged on every reconnect, `create food` `(Magical)` prefix and full-pack `you can't carry that many items.` blocked self-feeding, and `StreamParser` lacked patterns for `<383/383 276/276m ...> [day]`, `No cantrip or skill affects you.`, recall menu lines, weather transitions, `No help on that word.`, `Config which option?`, and status lines.
  - *Fixes (`survival.py`, `orchestrator.py`, `planner.py`, `ladder.py`, `mudlet_map.py`, `parser.py`)*: Expired/unrecoverable corpse recovery clears `corpse_recovery`, sets `recovered=False`, records failure in `lessons`, persists `regear_plan`, and backs off failed recoveries; bare `recall` menu sets `plain_recall_sets_point_only` and falls through to `word of recall` / recall books; `MudletMapBuilder` deduplicates repeated title-conflict warnings per instance; `assess_needs` & `_compute_needs` credit OOC Cleric heal spells; `satisfy_hunger` strips `(Magical)` prefixes and stows one non-food item into a bag when pack is full; `StreamParser` recognizes all observed `kzi.txt` & `2026-12-20#23-05-18.txt` lines.
  - *Verification*: Scenario 12 (`loriska_kzi_cleric_recovery`) in `dod_bot_pkg/replay_sim.py` + 4 targeted regression tests in `tests/test_master_reconciliation_regressions.py` (`OFFLINE_VERIFIED`).
- **Loriska Lv5 Cleric Rest-Stall & Ankheg Death Chain (`LL.txt`, `2,500` lines; specifically `L680-725` & `L1651-1825`)**:
  - *Observed Trace*: After killing an ankheg in `#1697 Study` at `8/64hp`, `21/146m` (`LL.txt:1689-1740`), the character cast `cure light` once (`You lost your concentration.`, `13/146m`), then sprawled to rest (`You sprawl out haphazardly.`), causing 3 subsequent heals to fail (`You're too relaxed to cast that spell.`). `LiveIntelligence.record_objective_cycle` flagged `stalled_objective:rest`, triggering `_run_no_task_recovery` -> `stand` -> `n` (`#1701`) -> `s` (`#1697`) at `8/64hp`, where a fresh ankheg (`An ankheg breaks through the floor!`) killed Loriska (`-3/64hp`) and pulled her soul to `#1730 Magical Room`. Meanwhile `corpse_recovery` stored stale `1716::Underground Hideout` instead of `#1697`.
  - *Fixes (`live_intelligence.py`, `orchestrator.py`, `survival.py`, `brain.py`, `combat.py`, `parser.py`, `db.py`, `world_intelligence.py`, `ladder.py`, `area_readiness.py`, `bosses.py`)*: Exempted `rest`/`sleep`/`meditate`/`recover` from `stalled_objective` detection and forbade `explore`/`recall` in `_run_no_task_recovery` below 50% HP; `cast_best_out_of_combat_heal` stands/wakes when non-standing or on `"too relaxed"` refusal and re-parses retried prompt vitals; `StreamParser` & `brain.py` recognize sprawl/too-relaxed resting states, bleeding wound messages, and ankheg flee acid blasts; stale mismatched `room_key` is synced from prompt `room_vnum` and preserved on `PLAYER_DEATH_RE` against post-death `#1730` soul pull; `cleanup_polluted_records()` removes prose-fragment mobs (`mobs.name`), polluted room titles, and bogus quest/test ladder rows; Chronicle area topics keep `min_level=None` without inheriting readability limits, `Becklineon Castle` is gated `< Lv35`, and cross-sea `relocate_zone` falls back to `travel_to_destination` when direct walking path is absent.
  - *Verification*: 6 brain-level tests in `tests/test_ll_death_chain_and_world_hygiene.py` (`OFFLINE_VERIFIED`).
- **Full `slist` Class Preloading (`2026-12-20#23-05-18.txt`, `1,672` lines) & Sprint 1–5 Audit Gap Closures (`2026-12-26`)**:
  - *Assimilation*: `BotBrain.assimilate_repository_knowledge()` idempotently imports all valid DoD class `slist` tables (`>= 12` classes including `Warrior`, `Cleric`, `Mage`, `Paladin`, `Psionicist`, `Thief`, `Ranger`, `Angel`, `Demon`, `Druid`, `Augurer`, `Vampire`) into `skills` gated by `slist_capture_import_ledger`, and tracks `cartobot-src (3).zip` absence explicitly (`absent_on_disk_using_fallback`) alongside `effective_source_hash`.
  - *Behavioral Closures*: Permanent light protection (`survival.py`, `equipment.py`), `HELP TRAIN` disabled pre-gate (`skills.py`), `HIT_MARGIN = 2.5` burst gate (`bosses.py`), favor hysteresis (`tolerated -> liked`) + `prefer_easy` routing (`survival.py`, `hunting.py`, `planner.py`, `bosses.py`), alignment `150/220` soft/max + unknown-alignment safety (`survival.py`, `combat.py`, `hunting.py`), and post-flee `step_away_after_flee()` before recall scrolls (`survival.py`, `combat.py`).
  - *Verification*: 9 offline brain-level & progression checkpoint tests (`Lv 1 -> 10 -> 25 -> 50 -> 75 -> 80 -> 90 -> 100 -> dualclass`) in `tests/test_knowledge_assimilation_fixes.py` (`OFFLINE_VERIFIED`).

## Direction-aware offline replay and current inventory baseline — 2026-12-28

- The earlier directional replay work from PR #3 was not merged and was based on an older `main`. Its changes have been ported to a fresh branch from the current `main` rather than relying on the stale PR branch.
- `dod_bot_pkg/replay_sim.py::import_raw_telnet_transcript` now accepts explicit four-tuples `(relative_time, text, prompt_hint, direction)`, with direction restricted to `inbound`, `outbound`, or `metadata`. Existing three-tuples retain their prior inbound meaning.
- `ReplayRunner.replay_capture` sends only inbound lines and raw byte chunks through `BotBrain.on_incoming_line`. Outbound commands and metadata are retained in sequence and trace records but are not parsed as server output. Planner evaluations are limited to inbound prompts. Replay reports `commands_issued=0`; this is an offline replay metric, not a claim about historical command causation.
- `dod_bot_pkg/egg_importer.py` canonicalizes a whitespace-wrapped sweeper topic only when removing whitespace yields exactly one HLIST topic. Ambiguous compact matches remain unchanged; no fuzzy multi-match selection is made.
- The existing full-corpus help check covers the 816 distinct HLIST topics. This subset result is not a repository-wide source-accounting percentage.
- `scripts/build_evidence_inventory.py` inventories tracked evidence and context files with SHA-256, byte size, and line/JSONL-record/JSON-document/archive-member/asset counts. It deliberately reports zero semantically dispositioned units until a reviewer records a disposition; inventory is not processing. Functional-integration percentage remains unmeasured until the useful-evidence denominator is established.
- Current repository sources extend beyond the six artifacts used in the earlier 20,195-line replay snapshot: `LL.txt`, `kzi.txt`, the Cartobot source/document/archive variants, AISTUDIO capture/report files, project notes, and the dated Cartobot website map/data archive must also be accounted for. The inventory script defines the reproducible tracked-file scope; it does not claim these additional sources have been semantically processed.
- No live game connection, credential access, character creation, or gameplay action was performed by this change. GitHub Actions run `52454769074` passed 8 inventory/disposition tests, 12 replay/simulation tests, 10 help-import/regression tests, and `compileall`; it published inventory artifact `18117745659`. The generated inventory covers 243 files / 71,586 total units and reports 0% semantically dispositioned, with functional integration and live verification unmeasured.

## Historical transcript direction audit — 2026-12-28

- The repository's plain-text logs are mixed-format, not uniformly response-only and not uniformly command-complete. Unambiguous client command echoes are present in some captures: `GPTR.txt:1-54` includes `help hlist`, then prompt-delimited `help movement`, `help movebasics`, and related requests; `GPTR2.txt:1-65` includes `quests`, `score`, `practice`, and `slist`; `2026-12-20#23-05-18.txt:1-2` begins with `slist mage` and later prompt-delimited class `slist` requests; `GPT3.txt:95-96` shows a prompt followed by `help hobgoblin keep`.
- Other logs do not show the command text at those boundaries. For example, `LL.txt:730-748` has prompts followed by blank lines and Avatar/server output; `kzi.txt:102-115` has prompts followed by `Ok.` and status/equipment output. The application logs in these files include state/goal/fix summaries, but those summaries are not a substitute for the actual command dispatched.
- Therefore direction must be classified per source and per record. An echoed command is outbound only when its position and syntax are unambiguous; game output, BotBrain diagnostics, prompts, session headers/footers, and blank separators remain distinct categories. Missing command text stays `UNKNOWN`/unpaired; do not invent commands or attribute state changes to a guessed command.
- The new four-tuple transcript API supports explicit direction labels, but it does not automatically infer direction for old plain-text files. Full-log replay still needs a deterministic source-specific classifier and must report command/response pairing coverage separately from parser line coverage. A replay-generated planner decision at a prompt is not evidence that the historical bot made that decision.

## Seven-log direction-classification run — 2026-12-29

GitHub Actions run `52455414788` classified every logical line in the seven named historical text captures in source order and emitted per-line JSONL plus per-source command/response summaries. The classifier only marks a known command as outbound when it immediately follows a recognized session header or server prompt. It never attributes an echo to the bot: actor attribution remains unknown/manual-or-bot.

| Source | Lines | Command echoes | Echoes with response before next prompt | Unpaired inbound lines |
|---|---:|---:|---:|---:|
| `GPT3.txt` | 112 | 2 | 2 | 0 |
| `GPTR.txt` | 242 | 15 | 15 | 1 |
| `GPTR2.txt` | 415 | 12 | 12 | 0 |
| `2026-12-20#23-05-18.txt` | 1,672 | 14 | 14 | 1 |
| `LL.txt` | 2,499 | 80 | 80 | 692 |
| `kzi.txt` | 672 | 0 | 0 | 406 |
| `egg.txt` | 17,082 | 0 | 0 | 12,219 |
| **Total** | **22,694** | **123** | **123** | **13,319** |

- All 123 detected command echoes had at least one response line before the next prompt (100% pairing among detected echoes). This is not proof that all commands were logged: 13,319 inbound lines remain unpaired, and the actor for every echoed command is unknown.
- `kzi.txt`'s `Config which option?` lines were initially misclassified as commands. The allowlist was narrowed and a regression added; the final run classifies all three as inbound unpaired server prompts, with zero command echoes in `kzi.txt`.
- `egg.txt` contains no explicit command echoes in this capture. Its 12,219 inbound lines are retained as unpaired; no help request is invented from the 829 prompt markers or help output.
- These are direction/pairing classifications, not semantic dispositions. They do not increase source accounting. The inventory remains 0/71,588 dispositioned, and functional integration remains unmeasured.
- Artifacts: `issue-2-classified-logs` (artifact `18117955565`) and `issue-2-evidence-inventory` (artifact `18116997224`).
