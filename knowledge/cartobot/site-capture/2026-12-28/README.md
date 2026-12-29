# Dawn of Demise world-knowledge archive

This is a dated extraction of **game-world information displayed by the Cartobot dashboard**. It excludes the linked Cartobot source-code ZIP and removes player-specific telemetry that is not reusable world knowledge.

- Website: https://gangien8000.ngrok.app/
- Capture date: 2026-12-28
- Branch: `cartobot/site-capture-2026-12-28`

## Cleaned datasets

| Dataset | Records | File | Contents |
|---|---:|---|---|
| Areas | 46 | [data/areas.jsonl](data/areas.jsonl) | Area name, vnum range, mapped-room count, map format |
| Rooms | 2,587 | [data/vnums.jsonl](data/vnums.jsonl) | Vnum, room name, area, exits, reusable structural flags |
| Mobs | 1,243 | [data/mobs.jsonl](data/mobs.jsonl) | Mob description and keyword |
| Items / sources | 737 | [data/items.jsonl](data/items.jsonl) | Item description, source type, location, price/count and identification text |
| Map topology | 46 maps | [maps/ALL_AREA_MAPS.dot](maps/ALL_AREA_MAPS.dot) | Original area graph topology from website-linked map data |
| Visual map exports | 46 areas | [maps/visual/](maps/visual/) | Original embedded SVG map panels combined into one SVG per area |
| PNG map screenshots | 124 panels across 46 areas | [maps/screenshots/](maps/screenshots/) | Actual Chromium screenshots of every rendered region/floor SVG panel; [manifest](maps/screenshots/manifest.json) |

## Deliberately excluded as Cartobot-specific

- Player identity, level, XP, kill/death totals, currency and deity/favor state.
- Character skill names and skill percentages.
- Room visit counts and the Cartobot-specific `danger` classification.
- Area-level unexplored-exit and danger-room counts.
- Mob kill-level estimates and Cartobot win/flee/death counts.
- Five item-table rows that were actually the named player/avatar being listed as an item source.

Reusable room flags such as `no-fight` and `healer` are retained. Mob descriptions and item-source locations are retained as world observations, but must still be checked against live game state before use.

## Visual map archive

Each `maps/visual/<area>.svg` is built from the **actual SVG map panels embedded in that area's website page**, preserving room geometry, exits, vertical-exit markers, room IDs, names and floor/region groupings. Cartobot-specific dialogue lines and death-state coloring are removed.

Both visual formats are now present: the SVGs preserve the original map geometry as scalable vectors, and **124 actual PNG screenshots** were captured in Chromium from every rendered region/floor panel across all 46 area pages. The screenshots are grouped by area under `maps/screenshots/`; the manifest lists each page, panel heading and file. Cartobot-specific danger/unexplored overlays were removed before capture while preserving room geometry, labels and exits.

## Data-quality and integration notes

- Every JSONL record retains its source URL.
- Room exits are preserved as rendered strings, including direction and destination vnum. Unknown/locked exits remain explicit text and must not be treated as traversable.
- The map SVGs preserve region/floor panel order. The combined DOT file retains source map boundaries as comments.
- This is a dated site snapshot, not a claim that every shop, item location, mob, or passage is currently present.
- Do not use this archive alone to infer combat safety, current mob strength, or character-specific target readiness.
- Reconcile room and exit identifiers with the existing Squishums SQLite knowledge store before ingestion. Preserve source provenance and resolve conflicts rather than overwriting newer live evidence.

## Files

- [Initial inventory and capture scope](INITIAL_CAPTURE.md)
- [Clean machine-readable datasets](data/)
- [All 46 map topology graphs](maps/ALL_AREA_MAPS.dot)
- [All 46 visual area maps](maps/visual/)
