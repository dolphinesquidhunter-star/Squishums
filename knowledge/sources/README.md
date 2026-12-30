# Original game-source captures

This folder contains the canonical, unmodified source captures used by Squishums' importers and evidence review. The current file paths are authoritative; the original names are retained below and in [the move manifest](../../docs/file_moves.json).

| Current path | Original path/name | Primary use |
|---|---|---|
| `areas.txt` | `areas.txt` | Area definitions imported by `scripts/build_master_db.py` |
| `egg.txt` | `egg.txt` | Help sweep, hlist, class/spell information, and runtime diagnostics parsed by `dod_bot_pkg.egg_importer` |
| `gameplay_log_2026-12-20.txt` | `2026-12-20#23-05-18.txt` | Gameplay observations and captured class SLIST data consumed by the brain/skills import path |
| `gpt3.txt` | `GPT3.txt` | Historical source capture |
| `gptr.txt` | `GPTR.txt` | Historical source capture |
| `gptr2.txt` | `GPTR2.txt` | Class SLIST and gameplay evidence used by tests and knowledge integration |
| `kzi.txt` | `kzi.txt` | Historical source capture |
| `ll.txt` | `LL.txt` | Gameplay/death-chain observations and regression-test provenance |

## Handling rules

- Treat these files as source evidence. Do not silently rewrite, normalize, or truncate them.
- Add new captures as new files with descriptive names; record original filenames, source dates, and hashes in the project evidence records.
- If a file is moved, update every runtime importer, script, test, and documentation reference in the same change.
- Keep live-verified, offline-tested, user-reported, inferred, conflicting, and unknown claims distinct. A source capture is not proof that a mechanic remains current in the live game.
