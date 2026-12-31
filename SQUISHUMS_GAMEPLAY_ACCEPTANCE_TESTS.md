# Squishums — Gameplay Acceptance & Regression Test Specification

## Purpose
Implement these tests in the existing Squishums repository and test infrastructure. The goal is autonomous Dawn of Demise gameplay from level 1 to 100, not a higher test count. This is a proposed acceptance specification, not a record of tests already implemented or passed. Cross-reference the exhaustive audit by its actual issue IDs and file/line evidence; do not invent mappings. This document does not replace that audit.

## Rules for Hydrogen
- Inspect the current repository, audit and existing tests before implementation. Record commit SHA, environment and exact commands.
- Reuse the existing brain, parser, planner, knowledge store, mapper and CommandGate. Do not create a separate bot.
- All live gameplay commands must go through CommandGate. Never bypass safety controls or expose credentials.
- Distinguish unit, replay, simulation and live results. Mocks are not proof of live gameplay or level progression.
- Use actual logs/help files and observed responses as fixtures; label synthetic fault injections and unverified mechanics. Preserve provenance.
- Assert state transitions and actual outcomes, not just command dispatch, a return value, or the existence of a DB row.
- Test negative cases, bounded retries, cooldowns and recovery. Do not silently skip failures.
- Run affected tests and the full regression suite after fixes. Record timeouts and failures, including existing failures.
- Maintain a finding -> test -> fix -> evidence ledger. Continue until every audit finding has a disposition, including non-testable findings with justification.
- Live tests require an authorized session and safe conditions. Do not deliberately kill a live character or risk valuable equipment to manufacture a test; use replay/simulation for destructive scenarios. Record live blockers honestly.

## Test cases
Each case must include setup, fixture provenance, command trace, expected state, actual state, pass/fail and relevant module/line references. For every case, verify CommandGate compliance and no unbounded retries. Where a mechanic is uncertain, verify against game evidence before asserting it.

| ID | Scenario / setup | Required outcome |
|---|---|---|
| GP-001 | Hungry; no food; affordable vendor known | Navigate, purchase, verify inventory, eat, verify hunger recovery, resume prior objective. |
| GP-002 | Hungry; insufficient currency | Find a viable safe earning opportunity, earn and verify funds, buy food; otherwise report blocked. |
| GP-003 | Purchase refused or inventory unchanged | Do not claim success; reassess and try a bounded alternative. |
| GP-004 | Death during combat (replay) | Recognize death and recall state, locate corpse, route to it, recover available gear, verify inventory and resume. |
| GP-005 | Route crosses known dangerous area | Select a viable safer route or explicitly report no safe route. |
| GP-006 | Escape command rejected | Verify location/combat state; do not claim escape; recover within retry limits. |
| GP-007 | Skill failure, lag or combat interruption | Reconcile state and adapt without flooding commands. |
| GP-008 | Better usable equipment available | Compare relevant class stats and restrictions, equip and verify actual equipment. |
| GP-009 | Ability unavailable to current class or level | Do not use it; select a valid alternative or train when eligible. |
| GP-010 | Available quest with known giver and objectives | Accept, track, complete and collect reward; verify each transition. |
| GP-011 | Unmapped room with valid exits | Record correct room and exits; navigate back without corrupting the map. |
| GP-012 | Restart after learning a vendor, route or quest | Reload knowledge and use it in a subsequent decision. |
| GP-013 | Cartobot knowledge identifies a vendor, trainer, quest giver or drop | Use imported evidence to select and reach the target; verify the gameplay outcome. |
| GP-014 | Repeated failed commands | CommandGate enforces configured repetition limits, cooldowns and stop behavior. |
| GP-015 | Long-running session with interruptions | Continue bounded, useful progress; log stalls, recovery and interventions. |
| ADV-001 | Vendor refuses purchase | Find another suitable source or report blocked. |
| ADV-002 | Vendor has insufficient gold for a sale | Retain item or find another accepting shop; verify transaction. |
| ADV-003 | Malformed or contradictory hazard data | Reject or quarantine invalid data; avoid treating it as verified. |
| ADV-004 | Movement fails or destination differs | Reconcile room state and replan; do not invent an exit. |
| ADV-005 | Skill unavailable to class | Reject skill and choose a valid alternative. |
| ADV-006 | Spell fails concentration | Verify effect and resources, adapt without infinite recasting. |
| ADV-007 | Trapped or blocked route | Attempt legitimate recovery within limits; report blocked if none. |
| ADV-008 | Equipment upgrade with class restrictions | Evaluate usability and actual stats before equipping. |
| ADV-009 | Conflicting knowledge claims | Preserve provenance and uncertainty; do not silently overwrite verified facts. |
| ADV-010 | Delayed or fragmented server response | Wait for complete state or bounded timeout; no command flood. |
| ADV-011 | Restart mid-quest | Restore objective and reconcile with current game state. |
| ADV-012 | Non-room titles resembling room headers (including reported 1715/1716 cases) | Do not create or corrupt map rooms from non-room output. |
| ADV-013 | No viable hunting target | Reassess available objectives or report blocked. |
| ADV-014 | Inferior dual-wield candidate | Retain superior legal equipment combination. |
| ADV-015 | Replay time advances | Hunger, thirst, cooldowns and regeneration follow the modeled clock and verified mechanics. |

## Additional audit-derived coverage
- Food and water: distinguish purchase from consumption; verify drink state; compare cheap nearby food with class-available create-food options. Verify spell names and availability from evidence.
- Economy: shops accept only appropriate goods, have limited funds and may refuse repeated sales. Preserve resources needed for planned purchases.
- Skills and spells: parse bare slist versus class-specific slist; avoid assigning another class's abilities to the character. Verify prerequisites, practice costs, unlock levels and actual success behavior against source evidence.
- Equipment: compare all relevant stats, class/level restrictions and slot combinations. Test rejected equips and misleading item names.
- Map and parser: distinguish room headers from other output, handle failed movement and fragmented messages, preserve valid existing rooms.
- Startup: empty DB seeding from egg/help sources, idempotent re-import, updated source provenance, and no silent loss of existing learned data.
- CommandGate: verify configured repeat windows, escalating cooldowns, spam lockout, stop command and state fingerprint against current implementation and audit.
- Knowledge: distinguish imported claims from observed facts; demonstrate that knowledge influences planning, not merely that rows exist.
- Test runtime: isolate slow SQLite initialization and asynchronous waits; report timeouts and ensure test cleanup.

## Progression trials
Start at level 1 and seek continuous autonomous progression. Checkpoints: 10, 25, 50, 75, 80, 90 and 100. Do not stop learning or reset the character at checkpoints. Use separate labeled simulated trials where live access is unavailable; never present them as live proof.

At each checkpoint record:
- Character class, level, XP, elapsed time and session identifier.
- Skills/spells learned and successfully used; equipment acquired and evaluated.
- Quests completed, rooms discovered, vendors/trainers located and knowledge learned.
- Survival events, deaths, recovery outcomes and unresolved blockers.
- Commands through CommandGate, rejected commands and retry/cooldown events.
- Human interventions, including manual setup and any intervention after start.
- Evidence references: logs, DB snapshots or read-only queries, test output and commit SHA.

Pass only when the checkpoint is reached with evidence. Report autonomous versus assisted progress explicitly. Level 100 requires demonstrated progression, not setting a level or importing a character at 100. After level 100, demonstrate continued learning and operation. Remort is a later objective, subject to verified game rules.

## Evidence and reporting
For each test record: ID; audit finding ID(s); severity; source file and lines; fixture source; test file and test name; execution type; exact command; expected and actual results; status (PASS/FAIL/BLOCKED/NOT RUN); evidence path; fix commit; retest result.

For each audit finding record: finding ID; severity; location; evidence; associated tests; fix or reason not applicable; verification status. Do not mark a finding resolved merely because a test was added.

## Execution sequence
1. Inventory the audit findings and existing tests; build the traceability ledger.
2. Implement deterministic regression tests and realistic replay fixtures.
3. Run tests, fix exposed defects and rerun affected tests and the full suite.
4. Run integrated gameplay simulations with controlled failures and persistent state.
5. When authorized live access is available, run safe live trials through CommandGate and collect checkpoint evidence.
6. Report remaining failures, blockers, coverage gaps and next concrete actions. Never claim a live milestone without evidence.

## Completion criteria
Every audit finding has a traceable disposition; all applicable regression tests pass or have explicit unresolved failures; integrated trials demonstrate verified state changes; live progression claims have actual session evidence. No silent skips, invented mechanics, fabricated results or bypassed safety controls.


## Starter departure and first leveling route (required gate)

After Testi's armor has been collected and confirmed by the live `equipment` listing, the character must reach Gurg, request a weapon, confirm the inventory delta, wield it, and verify the wield slot. The bot must then return southwest from the Smithy to the chest room and southwest again to the named Avatar of Hilorex. Bootstrap is not complete until this exact room is confirmed.

From the Avatar, use the exit direction actually reported by `look` (the current test fixture calls it `north`, i.e. the upward route), continue west into the western mob area, discover/confirm mobs, assess their level and danger, and begin safe hunting. Do not attack in the protected Avatar room. For the existing Hobgoblin Keep fixture, expected movement is: Smithy `southwest`, chest `southwest`, Avatar `north`, Outer Courtyard `west`, Western Wing; then consider/kill a suitable orc thief. The live server's reported exit labels take precedence over fixture naming.

Pass requires command-order evidence, verified intermediate room identities, the persisted return-to-Avatar bootstrap step, a safe mob selection, and an actual XP/kill delta. A plan selection or a successful command transport alone is insufficient.
