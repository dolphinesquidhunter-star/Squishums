# Issue #2 — complete knowledge database and repository ingestion

This feature branch makes BotBrain use its operational SQLite database through a separate read-only connection, adds all-table full-text retrieval and byte-exact BLOB storage, imports the repository's domain-aware Cartobot capture, and indexes every tracked file/archive member plus every distinct Git branch/ref with source provenance.

## Actual supplied functional database snapshot

The uploaded functional database snapshot was copied using SQLite's online backup and indexed independently on 2026-12-30.

| Check | Result |
|---|---:|
| Source tables | 148 |
| Source rows | 192,297 |
| Text rows indexed | 192,297 |
| Empty/non-text rows | 0 |
| Embedded binary asset values | 185 |
| Byte-exact BLOB copies verified by hash/size | 185 |
| SQLite integrity | `ok` |
| Foreign-key violations | 0 |
| Original source database unchanged | yes |

The complete table-by-table row inventory, source/output hashes, compressed artifact hash, and search smoke-test counts are recorded in [ACTUAL_FUNCTIONAL_DATABASE_INDEX.json](../evidence/issue2/2026-12-30/ACTUAL_FUNCTIONAL_DATABASE_INDEX.json).

## Install the indexed database

The downloadable package contains `dod_master_issue2_functional_indexed.db.gz`, the full JSON report, an archive SHA-256 file, and restoration instructions. Decompress it to `dod_master_issue2_functional_indexed.db` and retain the original DB as a rollback copy.

Use the indexed file as BotBrain's `BotConfig.db_path`. When no separate persistent-knowledge path is configured, BotBrain opens this same database using a second SQLite connection in query-only mode. It does not share the operational write connection.

## Ingest the full repository and all branches into the same database

From the root of a complete checkout of this branch:

```bash
python scripts/ingest_repository_knowledge.py \
  --database /absolute/path/to/dod_master_issue2_functional_indexed.db \
  --repo-root .
```

This single command:
1. Takes a SQLite online backup before changing the DB.
2. Imports the Cartobot site-capture archive into separate historical/unverified tables; it does not overwrite locally observed rooms/exits.
3. Rebuilds domain-specific FTS for topology, historical mobs, combat evidence, world claims, help, skills, items, and quests.
4. Indexes every row in every operational table and preserves database BLOB values byte-exactly.
5. Indexes every Git-tracked file, archive member, nested archive, binary map, screenshot, and source asset with content hash and provenance.
6. Indexes each distinct local/remote branch/ref under its own path/commit namespace, so branch-only material is not silently omitted.
7. Verifies all row manifests, all branch file manifests, binary counts, SQLite integrity, and foreign keys.
8. Restores the exact pre-run backup if ingestion or verification fails.

A successful script run reports `database_index.complete=true`, `repository_index.all_refs_complete=true`, binary-asset completeness, and `integrity_check=ok`. Keep the backup created by the script.

## Runtime decision use and safety boundaries

BotBrain and TaskPlanner now receive both the broad persistent full-text store and the domain-aware KnowledgeRepository. Planner context can retrieve area/topology, historical mobs, map assets, room telemetry, item acquisition sources, class/help, quest, and claim evidence. Historical mob outcomes and kill-level estimates can inform advisory ranking; historic death rooms can add route cost; historical item acquisition remains explicitly ineligible as proof that an item is currently identified or safe to equip. None of this bypasses live consider checks, CommandGate, current room/exit state, or other live safety gates.

## Evidence boundary

The actual-database JSON report proves full text-row accounting and BLOB preservation for that supplied snapshot. CI separately exercises the complete repository ingestion pipeline using a clean temporary database, all branch refs, synthetic/offline fixtures, idempotence checks, and runtime retrieval tests. The full repository/all-branch index has not yet been materialized into the delivered actual-database copy; run the combined command above to complete that last database-specific step. No live game session is claimed.
