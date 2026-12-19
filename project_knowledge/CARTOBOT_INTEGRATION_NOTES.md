# Cartobot Reference Implementation — Integration Notes

## Purpose
Cartobot is a working reference implementation and must be treated as executable behavioral evidence, not just another text corpus. Recover its useful algorithms, command priorities, prerequisites, recovery paths, state handling, and safeguards; compare actual behavior with Squishums and explain every divergence.

## Known reference behavior reported from prior project review
These are leads to verify against the current authoritative Cartobot source bundle, not substitutes for inspecting it:
- Hunger handling prioritizes carried food, then Hilorex/Avatar food for one copper, then shops, with class food spells considered according to availability and context.
- Survival needs are intended to take priority over combat, training, exploration, and grinding when urgent.
- Healing, fleeing, corpse recovery, and loot handling have existing logic worth comparing.
- Cartobot data was previously reported imported as 37 areas, 2,291 rooms, 5,858 exits, approximately 997 mobs, and 601 items. These are historical snapshots, not guaranteed current counts.
- User reports a newer Cartobot source bundle and egg/help corpus were supplied. Verify which source version is authoritative and whether the newest bundle is present in the repository.

## Required comparison
For every useful behavior, record Cartobot source path and exact function/line range; preconditions, state inputs, decision priority, commands, expected response, recovery path, safeguards; corresponding Squishums implementation and classification (complete, partial, missing, incorrect, incompatible, intentionally excluded); exact evidence for adaptation/exclusion; and an evidence-derived scenario exercising the real Squishums brain.

Do not equate matching function names or copied comments with equivalent behavior. Do not wholesale copy incompatible code. Adapt proven behavior into the existing architecture without duplicating managers or frameworks.

## High-value comparison leads
- Compare Cartobot hunger/food policy with Squishums `survival.py`; prior review found Squishums attempted class food creation before checking the Avatar at Hilorex.
- Compare Cartobot command/response handling with Squishums parser, orchestrator, and CommandGate.
- Compare Cartobot shop/economy logic with merchant acceptance, per-item limits, merchant cash, and reset observations.
- Compare Cartobot healing/flee/corpse/loot logic with the corresponding Squishums runtime path.
- Verify imported data has actual runtime consumers; imported map/catalogue data alone is not behavioral integration.

A complete current-source Cartobot-to-Squishums reconciliation has not yet been established. Populate the comparison ledger with exact source locations and test evidence.
