# Repository layout and canonical paths

This document is the navigation map for the Squishums repository. Use the current paths below when reading, editing, testing, or importing files. Historical names for moved files are preserved in [file_moves.json](file_moves.json); do not recreate those old paths.

## Runtime and application

- `dod_bot_pkg/` — primary Python runtime package. Keep Python modules here so imports such as `dod_bot_pkg.brain` remain valid.
- `dodbot.py` — root-level Cartobot-compatible Python entry point. It remains at the repository root for existing launch commands.
- `mudlet/dod_bot_bridge.lua` — Mudlet-side bridge and control panel. Its location is referenced by setup and runtime documentation.
- `Stage0_Verify.bat`, `Start_Autonomous_Verification.bat`, `Start_Bot.bat`, `Stop_Bot.bat`, `Stop_Verification.bat` — Windows launchers. Keep them at root; they resolve companion files relative to `%~dp0`.
- `server.ts`, `serverOps.ts`, `src/`, `index.html`, `package.json`, `bun.lock`, `tsconfig.json`, `vite.config.ts` — TypeScript/React/Vite application and server. Preserve conventional root paths used by package scripts and build tooling.
- `.env.example`, `dod_local_credentials.example.json`, `dod_profiles.json` — configuration examples/profile metadata. Real local credentials and the runtime database are not tracked.

## Source knowledge and reference data

- `knowledge/sources/` — canonical location for original game-source captures and gameplay logs. Current files: `areas.txt`, `egg.txt`, `gameplay_log_2026-12-20.txt`, `gpt3.txt`, `gptr.txt`, `gptr2.txt`, `kzi.txt`, and `ll.txt`. These are source evidence; preserve their contents and provenance. See [the source index](../knowledge/sources/README.md).
- `knowledge/cartobot/site-capture/2026-12-28/` — dated structured snapshot of Cartobot's world data, including JSONL datasets, DOT topology, SVG maps, PNG screenshots, manifests, and capture notes. Keep the date in the path; it identifies the snapshot, not a live/current world state.
- `cartobot/` — Cartobot reference implementation and extracted companion files. The importer prefers `cartobot-src (3).zip` when supplied; otherwise it verifies `cartobot/source3_manifest.json` against the exact Git blob fingerprints of `cartobot/dodbot.py` and `cartobot/README.md` and uses those extracted source (3) files as primary. A present but mismatched manifest blocks silent fallback. The source (1) zip and `public/assets/aistudio/cartobot_source_bundle_1__4dd07eea.txt` are legacy provenance only; they are never selected automatically and never override verified source (3). Explicitly pass a legacy bundle path only for historical comparison. Use `cartobot_3_source_status()` to verify the active source. The older root archive is preserved at `cartobot/archive/cartobot-src (1)-superseded.zip` for provenance.
- `public/assets/aistudio/` — historical AI Studio captures and related assets.

## Project knowledge, documentation, and reports

- `project_knowledge/` — durable project handover: master requirements, mechanics, gameplay-log findings, Cartobot integration notes, knowledge ledger, unresolved questions, and verification status. Read its [README](../project_knowledge/README.md) before changing gameplay behavior.
- `docs/` — operating instructions, progress/architecture notes, acceptance tests, test checklist, this layout map, and the file-move provenance manifest.
- `docs/file_moves.json` — machine-readable old-path to canonical-path mapping, including original Git blob SHA and byte size. Tests verify each moved file exists, each old path is absent, and the Git blob content hash is unchanged.
- `docs/*_report.txt` — report outputs and historical report snapshots. Several runtime modules intentionally write to these exact paths (including `dod_bot_pkg/supervisor.py`, `dod_bot_pkg/ladder.py`, `dod_bot_pkg/mastery.py`, and `dod_bot_pkg/supplies.py`). Do not move or rename these reports without updating their writers, configuration defaults, documentation, and tests together.
- `reports/` — consolidated audit/report documents, currently including `hydrogen_audit.md`.

## Scripts and tests

- `scripts/build_master_db.py` — imports source captures and Cartobot knowledge into the master SQLite database.
- `scripts/build_evidence_inventory.py` — inventories evidence files and tracks source coverage; its allowlist must use canonical paths.
- `scripts/classify_mudlet_log.py` — classifies captured Mudlet logs.
- `tests/` — Python unit/regression tests plus TypeScript server tests. Tests that use original source names as provenance labels (for example, log classification fixtures or historical line references) are not filesystem path dependencies.

## Path-change rules

1. Search the entire repository for the old path before moving or renaming a file; inspect runtime defaults, CLI scripts, configuration, workflows, tests, and Markdown links.
2. Update every filesystem consumer and documentation link in the same commit as the move.
3. Add or update a regression test for the new canonical path. For provenance-preserving moves, verify the moved file's Git blob SHA against `docs/file_moves.json`.
4. Preserve old names in `docs/file_moves.json` and relevant source notes; do not leave old root paths in active allowlists or default path resolution.
5. Do not move conventional entry points, package modules, launcher companions, generated report targets, or dated snapshots merely to make the tree look uniform. Their path is part of their interface.
6. Never claim complete runtime accessibility from a tree scan alone. Run the Python and TypeScript checks, and separately verify local Mudlet/game connectivity when the required local environment is available.
