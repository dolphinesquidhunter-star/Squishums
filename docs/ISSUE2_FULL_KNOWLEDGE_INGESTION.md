# Issue #2 — pre-populated knowledge database runtime contract

## Non-negotiable architecture
Squishums contains no source-data importer, archive-ingestion command, repository index builder, help/egg importer, SLIST importer, Cartobot importer, or runtime synchronization pipeline. The game bot opens an already-populated SQLite database and queries it. If the required database is missing or incomplete, preflight must fail clearly; it must not attempt to populate, repair, rebuild, or substitute another database.

## Runtime database
- `BotConfig.db_path` identifies the operational database.
- `PersistentKnowledgeStore` opens the configured database read-only (or uses the already-open operational connection when explicitly configured that way).
- Runtime queries must not create or seed gameplay knowledge tables, import files, download archives, rebuild indexes, or mutate historical Cartobot data.
- Historical Cartobot records are advisory only. Live room observations and CommandGate checks remain authoritative for movement and combat.

## Required preflight evidence
Before starting gameplay, verify:
1. The configured database exists and is a valid SQLite database.
2. SQLite `quick_check` and `integrity_check` pass.
3. Required gameplay tables are present and non-empty: `help_topics`, `skills`, `rooms`, `knowledge_claims`, and `world_knowledge_entries`, plus any required quest/shop/item tables.
4. SLIST coverage exists for all supported classes and levels 1–100.
5. Help-topic coverage and source provenance are intact.
6. Cartobot data is present only where supplied in the pre-populated database, with historical/unverified status preserved.
7. A read-only startup test proves that table contents and database bytes are unchanged.

A valid SQLite file or a repository-index-only database is not sufficient. Empty help, skills, quest, or shop tables must fail readiness.

## Database provisioning
The operational database must be supplied as an already-populated database artifact by the project owner or deployment environment. No script in this repository may create it by importing project files. Record the exact source artifact, byte size, SHA-256, schema/table inventory, row counts, and integrity checks in the acceptance evidence. Do not describe a CI-generated temporary database as deployed or operational.

## Acceptance boundary
This document specifies runtime consumption and verification only. It intentionally provides no import command, no database build command, and no fallback ingestion instructions. Level 1–100 autonomous gameplay and remort still require live server evidence; offline database tests cannot satisfy that criterion.
