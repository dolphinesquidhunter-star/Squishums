# Squishums Issue #2 — integrated knowledge database

## Package contents

- `dod_master_issue2_fully_integrated.db.gz` — compressed integrated SQLite database.
- `dod_master_issue2_fully_integrated_report.json` — verification report.
- `SHA256SUMS.txt` — checksums for package and companion files.

## Install

1. Stop BotBrain and create a separate backup of its current database.
2. Decompress `dod_master_issue2_fully_integrated.db.gz` to a new file named `dod_master.db` (or another path configured as `BotConfig.db_path`).
3. Start BotBrain using that path. With `persistent_knowledge_path` unset, BotBrain reads the same operational SQLite file through a separate query-only connection.
4. Keep the original and prior indexed database copies as rollback files until all runtime acceptance checks pass.

### Windows PowerShell

```powershell
$input = [System.IO.File]::OpenRead("dod_master_issue2_fully_integrated.db.gz")
$output = [System.IO.File]::Create("dod_master.db")
$gzip = [System.IO.Compression.GZipStream]::new($input, [System.IO.Compression.CompressionMode]::Decompress)
$gzip.CopyTo($output)
$gzip.Dispose(); $output.Dispose(); $input.Dispose()
```

### Python

```python
import gzip, shutil
with gzip.open("dod_master_issue2_fully_integrated.db.gz", "rb") as src:
    with open("dod_master.db", "wb") as dst:
        shutil.copyfileobj(src, dst)
```

## Verified coverage

- 156 tables; 212,118/212,118 rows indexed; zero unaccounted rows.
- 370/370 embedded DB BLOB values hash/size verified.
- 5,762 repository/file/archive-member manifests; 711 exact-byte blobs; 36,150 repository FTS chunks.
- 15 Git refs / 14 distinct commits; all ref manifests complete.
- Cartobot: 195 source files, 22,017 source units, 5,992 records, 185 maps/screenshots, 6,524 snapshot-scoped exits.
- 4,258 domain search documents and 4,258 FTS rows.
- SQLite integrity `ok`; zero foreign-key violations; zero checked blob/map hash failures.

## Historical and safety boundaries

The Cartobot dashboard is dated 2026-12-28 and is historical, not current player/account state. Player deaths and mob deaths are separate counters; learned character skill names/percentages were excluded. Historical exits are snapshot-scoped and unverified; they do not override live routes. Historical mob and room evidence is advisory only and cannot override live state, current safety checks, verified exits or CommandGate. Historical acquisition evidence does not prove an item is currently identified or safe to equip.

## Acceptance status

This database is an offline integrated artifact for the supplied operational DB and the accessible public Git refs. Private repository and unmounted Drive materials were not accessible through the connected account and are not assumed empty. Claim-level semantic mapping, hash-pinned BotBrain runtime replay, account/character isolation, equipment lifecycle and progression acceptance, rollback exercise, and live-game verification remain outstanding. **Issue #2 remains BLOCKED; the 21 acceptance criteria are not complete.**

## Database identity

- Integrated DB SHA-256: `9c7d82f4172018508a834905d04b8c8fa5b4263683606d39eb8e6aea88d03ffb`
- Original raw DB SHA-256: `9d063b45b4ca32783ef53cadc5ad1b9f8e359256a3526615d75b87d26c8b5f43`
- Prior indexed DB SHA-256: `852bed0fd7d3697dd26a3b7af23e560a5500663a8c8ae8c6ec2de5eef063d012`
- Repository index source commit: `e26f2594472eca4b420b571303c70522af4e0284`

The two binary deliverables are approximately 201 MB each and are not included as ordinary Git blobs. Their exact SHA-256 digests are recorded in `SHA256SUMS.txt`.