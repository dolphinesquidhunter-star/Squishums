# Squishums Project Knowledge

This directory is the durable project handover and evidence index for Squishums / Dawn of Demise. Read these files before changing gameplay logic. They supplement—not replace—the executable code, source corpora, SQLite knowledge database, tests, and live observations.

## Required workflow

For the runtime knowledge contract, see [Persistent local knowledge architecture](PERSISTENT_KNOWLEDGE_ARCHITECTURE.md). The brain must open an already-populated local SQLite database; it must not import repository files during startup.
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
- [Evidence inventory generator](../scripts/build_evidence_inventory.py) — reproducible tracked-source hashes and unit counts; not a semantic-disposition claim.
- [Historical MUD log classifier](../scripts/classify_mudlet_log.py) — source-ordered direction and explicit command/response pairing without inferring missing commands.
- [Evidence disposition ledger](EVIDENCE_DISPOSITIONS.md) — range-based semantic dispositions and separate offline/live verification metrics.

- [Persistent local knowledge architecture](PERSISTENT_KNOWLEDGE_ARCHITECTURE.md) — single-store offline startup, archive retention, provenance and runtime-access contract.
