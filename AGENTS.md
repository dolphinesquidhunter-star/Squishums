# Project Instructions for AI Agents

Before modifying Squishums, read `project_knowledge/README.md`, `docs/PROJECT_LAYOUT.md`, `docs/file_moves.json`, and the relevant knowledge files. These notes are mandatory project context, not optional background. Use canonical paths from the layout map; the move manifest preserves historical names.

## Evidence-first implementation
- Reconcile useful Cartobot behavior, all available gameplay logs, help/egg files, GPTR2 captures, verification reports, database knowledge, and user corrections before redesigning or reimplementing existing behavior.
- Trace each actionable mechanic from its original source through parsing, storage, retrieval, state, planning, CommandGate, execution, response parsing, outcome verification, and learning.
- Process complete source contents and record measurable line/record coverage. Never claim exhaustive review from samples, snippets, search results, or summaries.
- Preserve provenance and distinguish live-verified, help-documented, user-reported, inferred, conflicting, and unknown mechanics.
- When evidence is ambiguous, ask a precise question with exact source location and competing interpretations. Do not ask for information already available in the repository or prior project notes.

## Brain-level testing
- Turn gameplay observations and discovered mechanics into reproducible scenarios through the actual Squishums brain and existing runtime path.
- When the brain makes an incorrect decision, capture the decision trace, fix the root cause in the existing architecture, and rerun the original and related regression scenarios.
- Component/unit tests are useful but do not establish autonomous capability.
- Never bypass CommandGate, kill switch, prompt verification, cooldowns, session isolation, or safety restrictions for testing.
- Never autonomously use unknown, conflicting, unidentified, or potentially harmful consumables. Do not deliberately cause character death or perform destructive experiments.

## Scope discipline
- Reuse existing architecture; avoid duplicate managers/frameworks, speculative abstractions, unnecessary dependencies, and broad rewrites.
- Preserve unrelated working code and data. Use reversible migrations and document rollback for risky changes.
- Do not claim live verification, complete source coverage, autonomous progression, or level-100 capability without explicit evidence.

## Keep knowledge current
- Update the relevant `project_knowledge/` files and traceability ledger when mechanics, implementation, tests, or verification status change.
- Record exact source locations, files/functions changed, test commands/results, and commit SHA.
- Keep historical reports labeled historical; do not silently promote old results to current facts.
