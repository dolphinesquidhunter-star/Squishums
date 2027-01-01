# Unresolved Mechanics and User Questions

Ask questions only when complete available evidence cannot resolve an ambiguity. Before asking, inspect repository files, help corpus, logs, Cartobot source, prior user corrections, and database. Consolidate related questions and cite exact passages/locations.

## Required question format
- Question ID
- Source and exact location
- What is unclear
- Competing interpretations
- Why the answer changes implementation or safety
- What observation would resolve it
- Work that can proceed without the answer

## Known issues to resolve from evidence before asking
1. Currency discrepancy: Cartobot data reportedly indicates 1 platinum = 500 copper, while Squishums historically assumed 1 platinum = 1,000 copper. Inspect authoritative source and logs first.
2. Merchant behavior: reconcile accepted categories, per-item acceptance limits, finite cash, reset behavior, and whether CHA changes selling proceeds as well as purchase prices.
3. Corpse timing: help sources reportedly conflict. Prefer immediate recovery after natural death; do not test by deliberately dying.
4. Exact Mental Barrier INT increase and duration: inspect complete help corpus and captures before asking.
5. Scroll threshold boundary conditions and equipment/buff interactions: inspect exact help and live evidence before asking.
6. Verbatim public quest completion broadcast format (`public_quest_announcement_unverified_format` in `dod_bot_pkg/parser.py` and `dod_bot_pkg/quests.py`): live server output on `tdod.org:4000` when completing a quest has not been captured in current repository logs (`egg.txt`, `kzi.txt`, `LL.txt`). Exact channel tag (`[Quest]` vs untagged vs `"Congratulations to ..."`), punctuation, and inline reward fields (XP, glory, quest points, gold) must be verified from a real server broadcast capture. Offline parsing/reconciliation works against candidate formats while rejecting chat/tell/say chatter, so progression logic need not block on this pending live observation.

Do not ask the user to repeat information already present in project files, logs, previous corrections, or these notes. Do not block independent fixes while awaiting clarification.
