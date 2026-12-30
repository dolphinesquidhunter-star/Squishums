# Squishums Project Knowledge

This directory is the durable project handover and evidence index for Squishums / Dawn of Demise. Read these files before changing gameplay logic. They supplement—not replace—the executable code, source corpora, SQLite knowledge database, tests, and live observations.

## Repository navigation

- [Repository layout and canonical paths](../docs/PROJECT_LAYOUT.md)
- [File move and original-name manifest](../docs/file_moves.json)
- [Canonical raw game-source captures](../knowledge/sources/README.md)
- Original source captures live in `knowledge/sources/`; structured Cartobot world data lives in `knowledge/cartobot/site-capture/2026-12-28/`; the Cartobot reference implementation/archive lives in `cartobot/`.

## Required workflow
1. Read `MASTER_PROJECT_REQUIREMENTS.md` and the relevant domain notes before making changes.
2. Trace each mechanic from its original evidence through ingestion, storage, retrieval, decision-making, CommandGate, execution, response parsing, and outcome verification.
3. Distinguish verified live observations, offline test results, user-reported mechanics, hypotheses, and unknowns. Preserve provenance and contradictions.
4. Turn observed failures into reproducible tests through the real brain path; fix root causes and rerun the original and related scenarios.
5. Update the relevant notes and traceability ledger when evidence, implementation, or verification status changes.
6. Never claim exhaustive source review, live verification, autonomous progression, or level-100 capability without explicit evidence.

## Files
- [Master requirements](MASTER_PROJECT_REQUIREMENTS.md)
- [Cartobot integration notes](CARTOBOT_INTEGRATION_NOTES.md)
- [Game mechanics](GAME_MECHANICS.md)
- [Gameplay log findings](GAMEPLAY_LOG_FINDINGS.md)
- [Knowledge integration ledger](KNOWLEDGE_INTEGRATION_LEDGER.md)
- [Unresolved questions](UNRESOLVED_QUESTIONS.md)
- [Verification status](VERIFICATION_STATUS.md)
