# Issue #2 — pre-populated knowledge database runtime contract

## Non-negotiable architecture
Squishums contains no source-data importer, archive-ingestion command, repository index builder, help/egg importer, class-wide SLIST preloader, Cartobot importer, Google Drive database importer, or runtime synchronization pipeline for static knowledge. The game bot opens an already-populated SQLite database and queries it. If the required database is missing or incomplete, preflight must fail clearly; it must not attempt to populate, repair, rebuild, or substitute another database.

## Runtime database
- `BotConfig.db_path` identifies the operational database.
- The production CLI requires an existing database by default and runs SQLite integrity checks before starting.
- `PersistentKnowledgeStore` opens the configured database read-only (or uses the already-open operational connection when explicitly configured that way).
- Startup no longer requests `help <class>` or `areas` to fill missing knowledge, and no longer runs a class-wide `slist <class>` preloader. Active-character observations such as score, inventory, equipment, affects, practice status, and the character's own SLIST remain separate runtime state, not static cross-class knowledge imports.
- Runtime queries must not create or seed gameplay knowledge tables, import files, download archives, rebuild indexes, or mutate historical Cartobot data. Normal operational character/session state and explicitly observed live facts may be persisted without rewriting historical source records.
- Historical Cartobot records are advisory only. Live room observations and CommandGate checks remain authoritative for movement and combat.
- The unused Google Drive database-import UI and its client helpers have been removed.

## Required preflight evidence
Before starting gameplay, verify:
1. The configured database exists; it is not created on production startup.
2. SQLite `quick_check` and `integrity_check` pass, with zero foreign-key violations recorded in the deployment evidence.
3. Required gameplay tables exist and are populated: `help_topics`, `skills`, `areas`, `rooms`, `mobs`, `items`, `quests`, `quest_catalog`, `quest_givers`, `shops`, and `shop_items`.
4. Skill rows and completed SLIST capture status exist for all 13 supported classes: angel, assassin, augurer, cleric, demon, druid, mage, paladin, psionicist, ranger, thief, vampire, and warrior.
5. HLIST/help coverage reaches level 100 and source provenance is intact.
6. BotBrain's full readiness thresholds pass: 1,000 skill rows; 700 help topics and archived entries; 700 HLIST manifest entries; 100 command capabilities; 150 areas; 46 Cartobot areas, 2,500 rooms, 6,000 exits, 800 mobs, 700 items and 5,900 repository records; 46 SVG maps, 15 DOT maps and 124 screenshots; 100 knowledge claims and 100 world-knowledge entries; at least one quest catalog entry, quest giver, shop, shop item and NPC instruction; 1,000 repository search documents and five query templates.
7. Cartobot data is present only where supplied in the pre-populated database, with historical/unverified status preserved.
8. A read-only startup/preflight test proves that static knowledge rows and database bytes are unchanged.

The read-only DB verifier enforces the required populated tables, all 13 skill classes, and completed SLIST status. BotBrain additionally enforces the broader domain-count thresholds before autonomous start. A valid SQLite file or a repository-index-only database is not sufficient. Empty help, skills, quest, shop, or world-data tables must fail readiness.

## Database provisioning
The operational database must be supplied as an already-populated database artifact by the project owner or deployment environment. No script in this repository may create it by importing project files. Record the exact source artifact, byte size, SHA-256, schema/table inventory, row counts, and integrity checks in the acceptance evidence. Do not describe a CI-generated temporary database as deployed or operational. The 843 MB CI repository-index artifact is not an operational gameplay database; its core help, skills, quest, and shop tables are empty.

## Acceptance boundary
This document specifies runtime consumption and verification only. It intentionally provides no import command, no database build command, and no fallback ingestion instructions. Full source accounting, source-to-runtime traceability, evidence-derived offline replay, and level 1–100 autonomous gameplay/remort still require their own complete evidence. Live server verification remains separate; offline database tests cannot satisfy that criterion.
