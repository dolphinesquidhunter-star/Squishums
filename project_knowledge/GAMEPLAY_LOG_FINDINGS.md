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
- **Measured Line Counts (`wc -l`)**: `GPT3.txt` (`112` lines), `GPTR.txt` (`242` lines), `GPTR2.txt` (`415` lines), `egg.txt` (`17,082` lines), `2026-12-20#23-05-18.txt` (`1,672` lines).
- **Lv5 Unreachable `visit_location` False Completion (`dod_bot_pkg/quests.py`, `dod_bot_pkg/orchestrator.py`)**:
  - *Root Cause*: `QuestEngine._step_visit_location` evaluated `arrived = bool(cur_key and (not dest_keys or cur_key in dest_keys))`, which treated any unmapped quest destination (`dest_keys == set()` despite non-empty `room_hint`/`target_room`/`target_area`) as already arrived and completed!
  - *Fix*: When `dest_keys` is empty and a destination hint exists, mark the quest `needs_review` and return `outcome="visit_destination_unreachable"`, `executed=False`. `BotOrchestrator` now treats `executed=False`, `needs_review=True`, and `visit_destination_unreachable` as failure outcomes recorded in `ActivePlaySupervisor.lessons`.
  - *Verification*: Exercised end-to-end through `BotOrchestrator.step_once()` in `tests/test_master_reconciliation_regressions.py` (`OFFLINE_VERIFIED`).
- **Lv5 Quest Reward Hijack (`dod_bot_pkg/planner.py`, `dod_bot_pkg/equipment.py`)**:
  - *Fix*: `_quest_reward_goal_matches` and `evaluate_gear_run` exclude quests that are completed, abandoned, unsolvable, `needs_review`, or above the character's level (`suggested_level > char_lvl`). Verified through `TaskPlanner` & `BotOrchestrator` offline regressions.

## Offline corpus and replay snapshot — 2026-12-22

- `egg.txt` SHA-256: `376488fbff973280777c57e24ebf9f699ade6d99f324b88b3aea8fcf7818d809`. The importer found 822 HLIST rows (816 distinct topics; six duplicated entries), 816 help responses, and classified them as 814 captured, one refused, and one immortal-only. It extracted 832 knowledge claims (58 ambiguous), linked 348 conflicts, and retained 2,426 unparsed segments. In an isolated BotBrain database, the world-intelligence indexer indexed 815 topics and skipped one. These are ingestion/indexing counts, not proof that every claim changes a decision.
- At `egg.txt:3374-3375`, the sweeper request wraps `BECKLINEON CASTLE` as `BECKLINEO N CASTLE`, creating a false second topic and leaving the canonical hlist topic without a body. `egg_importer.py` now canonicalizes whitespace-rejoined topics only when the match against the hlist is unique. The corpus test verifies the canonical body exists, the wrapped false duplicate does not, and the deduplicated topic count is 816.
- Offline parser/planner replay processed 20,195 lines from six repository text artifacts. Every replay issued zero commands and retained `replay` provenance. The 1,672-line Dec 20 log had no recognized Bot prompts, no state transitions, and no planner decisions. Prompt-bearing captures produced planner traces, but all replays were marked `FAIL` because metadata, command echoes, and other unparsed lines exceeded the strict unknown-line threshold. `egg.txt` is a mixed runtime-diagnostic/help-sweep capture, not a pure gameplay transcript; 31 sensitive-looking lines were redacted before its diagnostic replay.
- Replay import now accepts explicit per-line `inbound`, `outbound`, or `metadata` directions. Outbound commands and metadata remain in the trace but are not fed to the game parser or executed; tests verify line preservation, state parsing, and zero dispatched commands. Existing plain-text logs do not reliably encode direction, so they still require source-specific classification before replay results can be treated as behavioral verification.
- Live verification remains blocked in this environment: DNS lookup for `tdod.org` failed and no local BotBrain/Mudlet bridge was listening on `127.0.0.1:4765`. No live character was created and no live gameplay was performed.

