# Squishums — Master Project Requirements

## Mission
Build a reliable autonomous Dawn of Demise MUD bot capable of developing a powerful, well-equipped character and progressing to level 100, with later remort/second-class capability. Optimize overall character capability, survival, wealth, knowledge, and time efficiency under verified game constraints—not merely level or damage.

## Repository and runtime
- Repository: `dolphinesquidhunter-star/Squishums`; verify current branch and commit before work.
- Game endpoint: `tdod.org:4000`.
- Runtime architecture: Python BotBrain, Mudlet Lua bridge, SQLite knowledge database.
- BotBrain has used `127.0.0.1:4765`; bridge routes include `/bridge/health`, `/bridge/connect`, `/bridge/push`, `/bridge/poll`, and `/bridge/disconnect`.
- The cloud development environment is separate from the user's local Windows/Mudlet environment. Do not assume access to local credentials, runtime files, game session, or machine.

## Non-negotiable engineering requirements
1. Recover and reconcile useful behavior from the Cartobot reference implementation rather than casually reimplementing it.
2. Process all available live gameplay logs, help/egg corpus, GPTR2 captures, Cartobot sources/data, verification reports, database knowledge, and user-supplied corrections. Establish measurable source coverage; do not claim completeness from samples.
3. Trace every actionable mechanic end-to-end: evidence → parser/importer → normalized data → database → retrieval → character/world state → planner → CommandGate → command → response parsing → outcome verification → persistent learning.
4. Exercise evidence-derived scenarios through the actual brain path. Component tests alone do not prove autonomous capability.
5. Fix root causes in existing architecture. Avoid duplicate managers, parallel frameworks, speculative abstractions, unnecessary dependencies, and broad rewrites.
6. Maintain provenance and distinguish live-verified facts, offline-only evidence, user reports, hypotheses, conflicts, and unknowns.
7. Ask precise questions only when available evidence cannot resolve an ambiguity. Continue independent work while awaiting answers.
8. Preserve working functionality, session isolation, security, kill switch, prompt verification, cooldowns, and all CommandGate protections.
9. Do not use unknown, conflicting, unidentified, or potentially harmful consumables autonomously. Do not conduct destructive experiments or deliberately cause character death.
10. Do not claim live autonomy or level-100 capability without demonstrating it.

## Required capability domains
Character creation; all seven attributes; skills/spells/prerequisites/proficiency/MinPos/combat style; full equipment-set evaluation; combat/hunting/recovery/loot/corpse recovery; quests/exploration/mapping; health/mana/psi/movement/hunger/thirst/food/water; consumable safety; buying/selling/merchant constraints/currency; progression/wealth/endgame; persistent knowledge and character/session isolation.

## Optimization standard
Treat gameplay as constrained multi-objective optimization. Evaluate marginal attribute value, class/race context, thresholds, equipment combinations, resource costs, expected rewards, travel/time, risk, and survivability. Do not invent undocumented formulas; use empirical evidence and label uncertainty.

## Completion standard
A mechanic is not integrated merely because it appears in a note, database row, parser, or function. It must be retrievable in context, affect the correct brain decision, pass safety checks, execute through CommandGate, and have its outcome recognized. Evidence-derived failures must become regression scenarios and pass after root-cause fixes.
