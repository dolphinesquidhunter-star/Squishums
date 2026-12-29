# Cartobot website knowledge archive

This directory contains **information extracted from the Cartobot website only**. It intentionally excludes the linked Cartobot source-code ZIP.

- Website: https://gangien8000.ngrok.app/
- Capture date: 2026-12-28
- Git branch: `cartobot/site-capture-2026-12-28`

## Captured website data

| Dataset | Records | File | Notes |
|---|---:|---|---|
| Player dashboard | 1 page | [raw/index.md](raw/index.md) | Player stats, passages, skills, top mob kills |
| Areas | 46 | [data/areas.jsonl](data/areas.jsonl) | Vnum ranges, room counts, unexplored exits, danger rooms |
| Rooms | 2,587 | [data/vnums.jsonl](data/vnums.jsonl) | Vnum, name, area, exits, flags, visits; raw source columns retained |
| Mobs | 1,243 | [data/mobs.jsonl](data/mobs.jsonl) | Mob description, keyword, kill level, wins, flees, deaths; raw columns retained |
| Items | 745 | [data/items.jsonl](data/items.jsonl) | Item name, source/how, location, price/count, identification text; raw columns retained |
| Map directory and region/floor index | 1 page | [raw/map.md](raw/map.md) | Global map overview and all region/floor summaries |
| Area map topology | 46 maps | [maps/ALL_AREA_MAPS.dot](maps/ALL_AREA_MAPS.dot) | Combined Graphviz DOT text, separated by source URL |
| Raw page text | 6 pages | [raw/](raw/) | Human-readable Markdown captures |

## Data quality notes

- The JSONL files retain each table row's `raw_columns` array and `source_url`, including rows with omitted optional cells. Normalized values are convenience fields; the raw columns are the authoritative transcription.
- Room table rows may omit exits and/or flags. Missing cells are represented as empty strings in normalized fields; visit counts are taken from the final source column.
- Mob table contains 1,243 rows. The earlier browser inspection's 365 figure was incomplete and is superseded by this full table extraction.
- Item table contains 745 rows. The site's “745 sources” label describes the number of item/source rows; some items have multiple source rows or no identification text.
- Area table contains 46 rows. The earlier preliminary 45-area count was incomplete.
- Area maps are archived as original Graphviz DOT topology, not inferred reconstructions. Each block in `ALL_AREA_MAPS.dot` begins with its original map URL.
- Four browser screenshots were captured during inspection (map index, room table, one area map, and its DOT page), but the browser's screenshot facility did not expose downloadable image files. Therefore **no screenshot files are claimed to be present in this repository**. The 46 DOT map files preserve the actual topology data, but do not substitute for screenshots.
- The linked source-code ZIP was deliberately not downloaded or archived, per the user's instruction.

## Suggested use in Squishums

Treat this as a dated external-world snapshot. Parse the room exits and DOT graph into the existing world/navigation model only after comparing identifiers and edge semantics with the current SQLite knowledge database. Preserve provenance and conflicts; do not overwrite newer live observations. The mob kill level is Cartobot's historical estimate, not a guaranteed safe target for another character. Item source/price/identification data should remain separate from verified current inventory or shop availability.

## Files

- [Initial inventory and source notes](INITIAL_CAPTURE.md)
- [Player dashboard text](raw/index.md)
- [Area table text](raw/areas.md)
- [Room table text](raw/vnums.md)
- [Mob table text](raw/mobs.md)
- [Item table text](raw/items.md)
- [Map index and region/floor summary](raw/map.md)
- [Normalized data](data/)
- [All area map topology](maps/ALL_AREA_MAPS.dot)
