# RECOVERY-001 — Death, Favor, Corpse Retrieval and Live-Test Gates
**Date:** 2027-01-01
**Repository baseline freshly fetched:** `dolphinesquidhunter-star/Squishums` main `d852e1904bafbf303f6c3e5153c56badac11f49c`.
**Coordination branch:** `coordination/master-operating-record-20270101`; task queue update commit `fb3b54553d5938babcbffb0eb4a77f6cfa1c1257`.
**Mode:** read-only source inspection and documentation; no live MUD commands, production code, database mutation, or merge.
## 1. Decision
**Do not resume live progression yet.** COORD-003 LIVE-025 safety release gates remain controlling. Corpse recovery can be researched and implemented offline in a separate bounded task, but must not be tested live until the safety gates in section 6 are met.
## 2. Verified Dawn of Demise mechanics from the existing 822-topic help sweep
Source: existing Library file `egg.txt` / `egg(1).txt`, extracted from the user's in-game help sweep. These are DoD help excerpts, not generic SMAUG assumptions.
- **HELP FAVOR:** Favor measures how much the deity favors the character. It can increase by following deity principles and decrease by going against the deity's wishes. High favor improves chance rolls and weapon bonuses; low favor penalizes the character. Supplication spends favor, with cost varying by supplication. Favor spans Damned to Loved, numeric -2500 to +2500. Deviating from the deity's alignment causes favor penalties for some actions.
- **HELP FAVOR_LEVELS:** Score-sheet ladder is Loved, Cherished, Honored, Praised, Favored, Respected, Liked, Tolerated, Ignored (0), Shunned, Disliked, Dishonored, Disowned, Abandoned, Despised, Hated, Damned (-2500). The in-game help does not publish exact numeric boundaries for every intermediate rank.
- **HELP DEVOTE:** Syntax `devote <deity>` and `devote none`. Leaving one deity for another sets favor to -1000 and blinds the character temporarily. Must `devote none` before devoting to another.
- **HELP SUPPLICATE:** Syntax is `supplicate corpse`, `supplicate object`, and `supplicate recall`. Supplication requires devotion and spends favor; each action has a different favor cost. `supplicate corpse` asks the deity to retrieve the corpse and place it at the character's feet. `supplicate object` creates the deity's divine Sigil for the character to wear while favor permits. `supplicate recall` returns the character to their normal recall point (Hilorex, Blackmoor Square, or guild) and bypasses a norecall flag. **Deadly characters must wait 10 ticks before supplicating for their corpse.** The help references REMAINS, DEITIES, FAVOR and DEVOTE.
- **HELP DEITIES:** The sweep contains DoD's pantheon names and alignments: Io (All), Akran (Balance), Athyra (Moon), Issola (Spirit), Olandyr (Life), Tecklai (War), Daren'guul (Demons), Aer'isalia (Magic), Lloth (Drow), Mordian (Evil), Ibiredan (Good), Kieron (Sun), Anggagok (Entropy), Indadareth (Death), Auriel (Courage), Aeliel'myr (Nature), Dralith (Wolves). Exact deity-specific favor rules and thresholds must be read from each DoD deity help entry; do not infer them from alignment labels alone.
- **REMAINS:** SUPPLICATE help points to REMAINS as the corpse status/location command, but the indexed excerpt retrieved in this pass did not include the full HELP REMAINS body. Treat output fields, corpse expiry semantics and multiple-corpse listing as requiring exact help/runtime confirmation.
- **HELP SUMMON:** Syntax `cast summon <character>`; summons a character from elsewhere in the game to the caster's location, stuns the spellcaster, and cannot summon characters who are fighting. This documents a character-summoning spell, not proof that mobs can summon the player after death.
## 3. Cartobot (3) observations and implementation precedent
Fresh Squishums main fetches at `d852e19`:
- `cartobot/dodbot.py` blob `8541cada8b89e65dbaec66ea52f5853435337a92`.
- `cartobot/README.md` blob `c77c5eba505336b0d877f67d42feffe5553c8562`.
- The source maintains deity/favor state, ranks favor words, tracks low favor and sacrifice/favor recovery, and has corpse/coin recovery logic.
- Cartobot's recovery code loops `get all corpse` / `wear all` because the five-item inventory cap means one pickup can leave more items behind. It checks `look in corpse` after loot; it separately retries coin retrieval and can stow an item to free an inventory slot. Do not clear recovery merely because the first `get all corpse` returned a success line.
- Cartobot's comments/README describe pursuing mobs/guards close behind after a flee and using an escape scroll immediately, sometimes after one step away. It also quarantines danger rooms and tracks death/flee cost per mob. This is evidence of pursuit/aggro behavior in its recorded runs, not evidence that every mob can summon the player after death.
- Cartobot source tracks favor from `worth`, notices inadequate favor, records the favor rank at which supplication failed, and rebuilds favor before further exploration. It also records a real risk of deity/race/alignment mismatch draining favor.
## 4. Current Squishums runtime source map
Fresh main source blob SHAs:
| File | Blob SHA | Observed responsibility |
|---|---|---|
| `dod_bot_pkg/brain.py` | `2c2c9b78b07a153dca026ebb3b55f10333a71f9a` | Parses death events, emits death integration event, halts bot / kill switch |
| `dod_bot_pkg/survival.py` | `fa4a2727a870b5355c5d303b05da590448321d34` | Corpse timer, help lookup, route cost, no-supplicate hazard test, supplicate-vs-walk recovery |
| `dod_bot_pkg/orchestrator.py` | `b6ecff142decebc3350557e126405af7f1628338` | Dispatches corpse_recovery task and invokes lost-corpse regear planning after failed/unrecoverable/expired recovery |
| `dod_bot_pkg/db.py` | `514f0b9e89ec5066079beefc85b4627c4f10242e` | Persistent corpse recovery logs, death analyses and favor fields |
| `tests/test_survival.py` | `d263da09aa3e0a3b236d0cb2807d8c9e5e8ab18b` | Fake supplication path, corpse timer and restart persistence tests |
| `tests/test_brain.py` | `2b7e4bb81509bf1901923253f2844ed88910d4c1` | Death event test asserts 15-minute timer and danger-room marking |
| `tests/test_command_gate.py` | `b27db9f74628ece92e8777b632be2fab40c04ca7` | Shared gate and anti-spam tests |
### Observed code behavior
- `SurvivalPlanner.start_corpse_timer` stores UTC death/deadline and room identity. `corpse_time_remaining` fails closed on ambiguous legacy monotonic-only records and caps the remaining window.
- `ensure_corpse_recovery_helps` reads HELP RECALL and HELP SUPPLICATE before use.
- `is_corpse_unrecoverable` currently special-cases known Ankheg/entry-aggro/Yigos hazard conditions and adjacent danger.
- `corpse_run_cost` uses room graph paths and treats a known unrecoverable hazard as infinite cost when supplication is unavailable.
- `recover_corpse` chooses deity supplication if a hazard/path/time condition applies; otherwise it walks a route. The inspected supplication branch sends `supplicate corpse`, then one `get all corpse` and `wear all`, clears the timer, and reports recovered. This is not equivalent to verified complete inventory recovery and differs from Cartobot's multipass behavior.
- `orchestrator.py` has a `corpse_recovery` task handler and can plan lost-corpse regear after unrecoverable/expired/failed recovery.
- `brain.py` halts on parsed player death. The complete event path that starts the corpse timer, persists the death room, and later safely re-enables the recovery orchestrator needs a full trace; the existence of a test assertion alone does not prove end-to-end behavior.
## 5. Risk model and proposed recovery decision tree
1. On death: latch all combat/progression commands off; preserve exact death room vnum/key, area, level, class, last attacker(s), combat log and timestamp. Do not auto-resume combat.
2. Classify the death room and surrounding rooms by no-supplicate flags, known aggro-on-entry mobs, roaming hunters, multi-mob density, route confidence, level range, and recent player death/flee history.
3. Read `remains` (after confirming exact help syntax/output) to establish each corpse's identity, room and remaining lifetime. Never assume a corpse exists from a stale timer alone.
4. Check current deity, favor word/score, alignment compatibility, and known cost/threshold for `supplicate corpse`. For deadly characters, enforce the 10-tick delay from DoD HELP SUPPLICATE.
5. Prefer corpse supplication only when help/runtime proves available and the character is in a safe, ground-level room; confirm server success and verify corpse arrival before looting.
6. If supplication is unavailable (no deity, insufficient favor, no-supplicate room, deadly delay, command refused), calculate a verified route that accounts for character level and danger. Do not send a naked character into a known hunter/aggro corridor without a separate safety decision.
7. If Cartobot-observed or user-reported pursuers are plausible, prioritize immediate escape/retreat and safe staging; avoid unnecessary look/equipment/inventory chatter while a pursuer can close. Do not infer a summon ability from generic HELP SUMMON.
8. Loot to completion: repeat `get all corpse` and `wear all` with a strict bound, inventory capacity checks, container stowing, explicit coin pickup, and repeated `look in corpse`/inventory verification. Account for multiple corpses and item-specific retrieval.
9. Only clear corpse timer/recovery state after the corpse is confirmed empty or all recoverable items are accounted for; record items left, lost, rotted or blocked and create regear plan for confirmed losses.
10. Before progression resumes, verify safe room, vitals, equipment, inventory, resources, deity/favor and no active aggro; require operator approval after any unrecoverable death or uncertain item loss.
## 6. Live-test restart gates
Live progression remains prohibited until every gate below passes:
1. **COORD-003 P0 safety:** F1–F8, F11 and F12 repaired in a pinned candidate and integrated in the intended test branch; F13–F15 also resolved or explicitly risk-accepted with evidence. No post-halt wire writes; no attack fall-through; unknown/stale/zero HP fail closed; confirmed escape only.
2. **Regression:** T1–T21 pass on the candidate, with tests shown to fail against the defective baseline. Include stop races across send lock, pager, bridge, reconnect, restart and orchestrator startup.
3. **Randomized stress:** 10,000-step fake-server run with global command budgets; zero writes after halt; zero combat commands in EMERGENCY/INCAPACITATED/HALTED; attach raw artifacts.
4. **Incident replay and static proof:** reproduce the spam/HP/escape incident paths with sanitized logs; static call-graph proof that all transports share one wire writer.
5. **Offline CI:** latest candidate SHA has all required Python, TypeScript, typecheck, build and server-test jobs completed successfully; no cancelled or skipped required job.
6. **Workflow containment:** live workflows manual-only, dedicated test identity only, one shared concurrency group across all live tests, strict command/time budgets, isolated DB/artifacts, no push-triggered live sessions.
7. **Recovery-specific offline tests:** no-supplicate rooms, favor insufficient, deadly 10-tick delay, multiple corpses, inventory full, coins left, bag stow, rotting deadline, roaming/pursuer threat, mob-specific summon hypothesis, and complete corpse-empty verification.
8. **Preflight:** fresh pull of main and candidate; record exact SHAs; confirm dedicated test character, level, class, room, vitals, inventory, equipment, recall point, deity/favor, DB isolation, and operator kill switch.
9. **Supervised canary:** user explicitly authorizes one short test after all above gates; begin read-only, then a tightly bounded recovery-only action with one command at a time and immediate stop on any unexpected output. No autonomous leveling/quest/hunting during the canary.
10. **Post-test:** reconcile full command log, server responses, corpse/inventory snapshots and DB writes; independent reviewer signs off before expanding scope.
## 7. Immediate work batch / task status
- Claude mechanics research: GitHub issue [#88](https://github.com/dolphinesquidhunter-star/Squishums/issues/88), COORD-005. Issue created; agent receipt/execution not confirmed.
- ChatGPT runtime audit: GitHub issue [#89](https://github.com/dolphinesquidhunter-star/Squishums/issues/89), RECOVERY-001. Started in this session; read-only source inspection underway.
- Hydrogen: continue existing LIVE-025 P0 repair assignment only; no overlapping corpse-recovery implementation until P0 is accepted.
- Shared coordination task queue updated on `coordination/master-operating-record-20270101` in commit `fb3b54553d5938babcbffb0eb4a77f6cfa1c1257`.
## 8. Evidence caveats
- Dyrdex/Realms of Despair pages found during web research are not Dawn of Demise and must not be used as DoD authority. Their deity names and numeric thresholds are excluded.
- The user's report that mobs killed by the character may summon the naked character back after death/area exit is retained as a high-priority user-reported hazard, but the specific mechanic needs exact DoD mob/area/help/log proof. Cartobot does independently document fast roaming pursuit after flee.
- The HELP sweep states supplication costs vary but does not provide numeric corpse/object/recall costs in the captured SUPPLICATE text. Do not invent values.
- The HELP sweep includes `SUPPLICATE` but the full `REMAINS` help body was not recovered in this search. Do not invent corpse decay duration.


## 9. RECOVERY-001 source trace completed — additional confirmed code-level gaps
A further fresh trace at main SHA `d852e1904bafbf303f6c3e5153c56badac11f49c` established:
- The death timer is started in `dod_bot_pkg/combat.py` (blob `9758c540b73b78a07403935f52ae961fe6727056`) on prompt HP reaching zero and on parsed `combat_death` / `You have been KILLED`; it also flags the death room dangerous and marks some Ankheg/Yigos hazards as supplicate-only. This explains the existing brain death-timer test; the timer is not started by the brain death-event handler itself.
- `dod_bot_pkg/integration.py` (blob `4c145cb5f5f192a55cf8e08185348f5f6a92136d`) handles the death event by clearing hunt targets/buffs and recording supervisor recovery state. It does not itself start the timer or schedule recovery.
- The orchestrator has a corpse_recovery task handler, but the end-to-end restart/resume path after `brain.py` engages botstop on death still needs verification. Do not assume the supervisor recovery record overrides the kill switch.
- The own-corpse recovery implementation in `survival.py` has a concrete completion-verification gap: the supplication path ignores the return values of `get all corpse` and `wear all`, clears the timer after the supplication command returns GateResult `ok`, and records `recovered`. The route path checks only the first `get all corpse` outcome and clears the timer when it is `ok`; neither path verifies the corpse is empty or all items/coins were recovered.
- `EquipmentManager.loot_corpse_multipass()` exists in `dod_bot_pkg/equipment.py` blob `c0be904216a4d7f8f35939b68f6eb2ecb39361f9`. The orchestrator calls it in ordinary post-kill hunting loot when carry capacity is tight; it is not used by the own-corpse recovery function in the inspected path. Its exact suitability for own corpses must be assessed before reuse.
- Existing `tests/test_survival.py` covers a fake corpse with one cloak and a short-time supplication decision, plus timer persistence. It does not test full inventory, multiple loot passes, leftover corpse items, coins, multiple corpses, no-corpse response, deadly wait, or timer-clear verification. This is a confirmed test-coverage gap.
### New bounded implementation backlog
- **RECOVERY-002:** [Issue #90](https://github.com/dolphinesquidhunter-star/Squishums/issues/90) — complete corpse recovery verification and multipass item retrieval. Owner: Hydrogen after P0 LIVE-025 acceptance only. Status: BLOCKED ON P0; do not begin implementation or live testing before explicit authorization.


## 10. End-to-end death stop and restart path — source trace update
Fresh main pull still resolves to `d852e1904bafbf303f6c3e5153c56badac11f49c`; relevant source blob SHAs are unchanged.
- `combat.py` starts the persistent 900-second UTC corpse timer when a prompt reports HP at or below zero during an active fight; it stores death room vnum/key and flags known Ankheg/Yigos/unrecoverable hazards.
- `brain.py` handles parsed `combat_death` and fallback `You have been KILLED` text by feeding the combat parser, emitting the integration death event, and calling `halt_with_alert`. That engages orchestrator stop and persisted `kill_switch_active`; the HTTP outbound queue is filtered for command packets.
- `integration.py::_on_death` clears hunt target and buff/debuff state and records supervisor activity as recovering. It does not start the corpse timer or dispatch a recovery task.
- `planner.py` has a priority-first corpse check: while `corpse_time_remaining()` is non-None and not on corpse-recovery backoff, it returns `corpse_recovery` before lower-priority work, using the persisted death room key as target.
- `orchestrator.py` dispatches `corpse_recovery` to `SurvivalPlanner.recover_corpse()`. Explicit `orchestrator.start()` clears the kill switch and resets supervisor recovery state; with the corpse timer still active, the planner should then select corpse recovery before progression.
- **Unverified integration boundary:** this is a static source-path trace, not an executed end-to-end test. No test currently demonstrates death → halt → operator-authorized restart → first planner task is corpse_recovery, with no intervening unrelated action. Add that as a required integration test. The restart is an explicit operator action; do not auto-restart after death.
- **Confirmed timer-completion gap:** supplicate path clears the timer after supplication GateResult `ok`, ignoring loot/wear outcomes; route path clears after one `get all corpse` GateResult `ok`. Neither verifies corpse-empty state or inventory completeness. Existing one-cloak test does not exercise this.
- **Scope:** no code edits, DB changes, live commands or merges. Recovery implementation remains blocked on P0 LIVE-025 acceptance and explicit director authorization.
