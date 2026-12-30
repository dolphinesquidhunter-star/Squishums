# Issue #2 read-only knowledge sidecar

## Available artifact

The ChatGPT Library contains `issue2-repository-knowledge-index.zip`:
- ZIP size: 136,368,668 bytes
- ZIP SHA-256: `9bdebd3cd18f3e3680278e10b4b439f40b64152f163649a459644fed9694e093`
- Embedded SQLite file: `squishums-repository-ingestion-ci.db`
- SQLite size: 928,423,936 bytes
- SQLite SHA-256: `a9a27468a0da10841849cc6fdfa5cf7c908abd2a06675ae4249fc978294e691e`

Verified contents include 817 help topics, 1,394 class skill/SLIST rows across 13 classes, 835 knowledge claims, 2,426 preserved unparsed help segments, 5,992 Cartobot repository records, 185 map/screenshot assets, 50,975 knowledge FTS rows, 47,014 repository FTS rows and 8,644 domain-search documents.

## Important: sidecar, not operational database

This artifact is useful as a read-only historical/reference knowledge sidecar. It is **not** a replacement for the populated operational `dod_master.db`. The strict operational verifier rejects it because live gameplay tables are incomplete or empty, including areas, rooms, mobs, quests, quest catalog, quest givers, shops, shop items and class-crawl completion. Do not point `DOD_DB_PATH` at this file.

The full integrated operational database is separately identified by SHA-256 `9c7d82f4172018508a834905d04b8c8fa5b4263683606d39eb8e6aea88d03ffb` (1,208,860,672 bytes). Its binary package is not currently available in the Library/repository.

## Install as a read-only sidecar

1. Extract `issue2-repository-knowledge-index.zip` to a stable local folder. The database inside is `squishums-repository-ingestion-ci.db`.
2. Keep `DOD_DB_PATH` pointed at the existing populated operational database that passes `dod_bot_pkg.db_verify`.
3. Set `DOD_PERSISTENT_KNOWLEDGE_DB` to the extracted sidecar database path.
4. Start BotBrain. `PersistentKnowledgeStore` opens the sidecar using SQLite `mode=ro`; `KnowledgeRepository` uses the same read-only connection. The operational database remains the separate writable connection for live state and gameplay.
5. Verify the sidecar hash before use and retain the ZIP as an unchanged backup.

### Windows PowerShell

```powershell
Expand-Archive .\issue2-repository-knowledge-index.zip .\data\issue2-knowledge
$env:DOD_PERSISTENT_KNOWLEDGE_DB = (Resolve-Path .\data\issue2-knowledge\squishums-repository-ingestion-ci.db).Path
```

### Linux/macOS

```sh
unzip issue2-repository-knowledge-index.zip -d ./data/issue2-knowledge
export DOD_PERSISTENT_KNOWLEDGE_DB="$PWD/data/issue2-knowledge/squishums-repository-ingestion-ci.db"
```

Historical help, skill, mob, room, exit, item-source and map evidence remains advisory. It does not override current character proficiency, live room state, current shop inventory, `consider`, safety checks or CommandGate. This sidecar does not by itself prove live gameplay readiness, 1–100 progression, or remort completion.
