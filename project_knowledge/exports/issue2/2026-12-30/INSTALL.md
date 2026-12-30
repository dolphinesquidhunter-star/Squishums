# Squishums Issue #2 — fully integrated knowledge database

## Contents

- `dod_master_issue2_fully_integrated.db.gz`: integrated SQLite database.
- `dod_master_issue2_fully_integrated_report.json`: exact row, repository, asset, provenance, search, integrity and SHA-256 report.
- `SHA256SUMS.txt`: SHA-256 digests for included files.

## Installation

1. Stop BotBrain and make a separate backup of its current database.
2. Decompress `dod_master_issue2_fully_integrated.db.gz` to a new file named `dod_master.db` (or another path configured as `BotConfig.db_path`).
3. Start BotBrain using that path. With `persistent_knowledge_path` unset, BotBrain reads the same operational SQLite file through a separate query-only connection.
4. Keep the original and prior indexed database copies as rollback files until your full acceptance/replay checks pass.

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

## Verified contents

- **156 tables; 212,118/212,118 text-indexed rows**; 0 unaccounted rows.
- **370/370 embedded database BLOBs**, exact bytes and SHA-256 verified.
- **5,762 repository/file/archive-member manifests; 711 repository blobs; 36,150 repository FTS chunks**, each blob hash and byte length verified.
- **15 Git refs / 14 distinct commits**, every ref with complete per-ref tracked-file accounting.
- Cartobot capture: **195 source files, 5,992 source records, 6,524 snapshot-scoped exit observations**.
- Cartobot visual assets: **185 exact-byte assets** (15 DOT maps, 46 SVG maps, 124 screenshots), 1,715,397 bytes total; each asset hash verified.
- Domain search: **4,258 documents** with 4,258 FTS rows.
- Database index search hits include: ankheg=681, death=10,707, fireball=61, hobgoblin=38,976, map=2,971, quest=710, shargugh=19.
- SQLite integrity: **ok**; foreign-key violations: **0**; database BLOB hash failures: **0**; repository blob failures: **0**; map asset failures: **0**.

## Historical evidence and safety

The Cartobot dashboard is dated **2026-12-28** and explicitly marked historical, not current player/account state. Player deaths and mob deaths are separate counters; learned character skill names/percentages remain excluded. Historical room exits are snapshot-scoped and unverified; they do not override live routes. Historical mob and room evidence may inform conservative advisory ranking, but live state, current consider/safety checks, verified exits and CommandGate remain authoritative. Historical acquisition evidence is not proof that an item is currently identified or safe to equip.

## Acceptance boundary

This is an offline integrated database artifact for the accessible supplied operational DB and enumerated public Git refs. It does not include repository/Drive sources that were inaccessible through the connected account; those remain unknown/not enumerated, not assumed empty. A hash-pinned full BotBrain replay with outbound actions intercepted, semantic claim-to-consumer disposition, account/character isolation verification, equipment lifecycle/progression acceptance and a rollback exercise remain separate gates. No live MUD session was run. Issue #2 remains **BLOCKED** until all 21 acceptance criteria are independently satisfied.

## Database identity

- Integrated DB SHA-256: `9c7d82f4172018508a834905d04b8c8fa5b4263683606d39eb8e6aea88d03ffb`
- Original raw DB SHA-256: `9d063b45b4ca32783ef53cadc5ad1b9f8e359256a3526615d75b87d26c8b5f43`
- Prior indexed base DB SHA-256: `852bed0fd7d3697dd26a3b7af23e560a5500663a8c8ae8c6ec2de5eef063d012`
- Repository artifact source commit: `e26f2594472eca4b420b571303c70522af4e0284`