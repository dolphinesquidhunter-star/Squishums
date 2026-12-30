# Issue #2 read-only knowledge sidecar

## Available artifact

The ChatGPT Library contains `issue2-repository-knowledge-index.zip`:
- ZIP size: 136,368,668 bytes
- ZIP SHA-256: `9bdebd3cd18f3e3680278e10b4b439f40b64152f163649a459644fed9694e093`
- Embedded SQLite file: `squishums-repository-ingestion-ci.db`
- SQLite size: 928,423,936 bytes
- SQLite SHA-256: `a9a27468a0da10841849cc6fdfa5cf7c908abd2a06675ae4249fc978294e691e`

Verified contents include 817 help topics, 1,394 class skill/SLIST rows across 13 classes, 835 knowledge claims, 2,426 preserved unparsed help segments, 5,992 Cartobot repository records, 185 map/screenshot assets, 50,975 knowledge FTS rows, 47,014 repository FTS rows and 8,644 domain-search documents.

## Cartobot source provenance — reconciled to authoritative source (3)

The authoritative Library archive `cartobot-src (3).zip` has SHA-256 `23fa681d32e48fb683243a11c573c7abf35ce71676510c53c0703381f0c93fee` (228,548 bytes; six files). The PR #14 branch now contains all six files at the exact source-(3) byte content. Commit `4a9c2ee270656afd4a24fc4d0b6af71db13119ca` replaced only `cartobot/dodbot.py` and `cartobot/README.md`; the other four already-matching files were left unchanged.

| File | Bytes | Authoritative source-(3) SHA-256 |
|---|---:|---|
| `cartobot/dodbot.py` | 457,969 | `55c33865c5026f8f42b7eb7bce53c82b1318ce0746c2399e4795c69e64567a05` |
| `cartobot/README.md` | 215,357 | `539d838954eaa1e5c8c2599902b4f2bea503889d72bfc8c060a313fd7203c9ca` |
| `cartobot/render_map.py` | 8,491 | `bad42f0f92d3476ef33d5c2182e782e1d8383f2b78d3f8b9126d142315793fd9` |
| `cartobot/html_pages.py` | 12,065 | `bcde2be9fbbad3fd2bff895310a62db742f69250dcd7cfc1856526ff37e2b4a8` |
| `cartobot/quotes.py` | 7,204 | `bb15fe951ab1d5b253a435991f254e80d9fc08c16ee373b2d1a20278c1987b76` |
| `cartobot/html.sh` | 63 | `4aad128a0fc98b4eb921e56814e611430976d3de2cbb2f7352d396ad176d72dc` |

A regression test, `tests/test_cartobot_source3_provenance.py`, pins all six byte sizes and SHA-256 values so a future source-(1) reversion fails CI. The branch source files are now reconciled; **the previously generated 928 MB read-only sidecar still needs a fresh source-index build** before it can be claimed to index these two updated source files. Do not restore runtime importers or mutate the operational DB to perform that rebuild.

The method-level AST comparison remains useful historical context: source (3) has 254 definitions versus 277 in source (1); the 23 source-(1)-only methods are not requirements from authoritative source (3). The historical archive and generated source-(1) bundle remain preserved and retrievable only through explicitly superseded historical queries.

Separately, the Cartobot **world-data** capture is provenance-verified: snapshot `cartobot-repository:4d87bbf6bca98689629e`, importer version `cartobot_repository_archive_v2`, 195 source files and 22,017 source units under `knowledge/cartobot/site-capture/2026-12-28/`. All 195 source-file SHA-256 values match exactly between `cartobot_repository_sources` and the branch repository file inventory. This site-capture dataset is distinct from the Cartobot source-code archive (3), and its areas/rooms/exits/mobs/items remain valid preserved world data.

## SLIST source provenance and MinPos boundary

The 1,394 historical class-skill rows are backed by 1,394 rows in `slist_skill_source_evidence`, all from `2026-12-20#23-05-18.txt` (SHA-256 `20e24ff12a9c15584d2ce19cd7e51ec1c0a825536d549b4c8e7fd9349dc7fa91`; captured `2026-12-20T23:05:18`). The capture contains 14 `slist <class>` commands and normalizes to 13 classes; the `psioncist` spelling is an alias for `psionicist`. The per-class row counts and line-level raw text are retained in the sidecar evidence table. A highest unlock level below 100 for a class is not by itself proof of a missing capture: SLIST lists skill unlocks, not one row for every level.

The largest `egg (1).txt` file (SHA-256 `376488fbff973280777c57e24ebf9f699ade6d99f324b88b3aea8fcf7818d809`) is **not** the source of those class rows. It contains the SLIST help topic and an example `slist 2 2`, but no per-class `slist <class>` capture. The class data comes from the separate dated capture above.

The historical `skills` rows have NULL `min_pos` and `required_style` for all 1,394 entries. Those constraints must be learned from the live character SLIST output; do not infer them from this catalogue. Runtime `get_class_skills` exposes source path/hash/line range/raw text and marks every row historical, catalogue-only and non-executable until current-character proficiency evidence exists.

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
