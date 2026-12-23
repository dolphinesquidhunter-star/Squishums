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
