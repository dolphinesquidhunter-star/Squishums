# Dawn of Demise world knowledge and historical telemetry

This is a dated extraction of information displayed by the Cartobot dashboard. It excludes the linked Cartobot source-code ZIP. The archive keeps reusable game-world records and preserves Cartobot's observational telemetry as explicit, source-labelled fields rather than discarding it.

- Website: https://gangien8000.ngrok.app/
- Capture date: 2026-12-28
- Main integration branch: `main`
- Historical telemetry timestamp: dashboard snapshot at 2026-12-28 20:28:45; earlier player summary timestamp 18:21:07.

## World datasets

| Dataset | Records | File | Contents |
|---|---:|---|---|
| Areas | 46 | [data/areas.jsonl](data/areas.jsonl) | Area name, vnum range, mapped-room count, unexplored-exit count, danger-room count |
| Rooms | 2,587 | [data/vnums.jsonl](data/vnums.jsonl) | Vnum, name, area, exits, original flags, visit count, death-room marker, map frontier marker |
| Mobs | 1,243 | [data/mobs.jsonl](data/mobs.jsonl) | Mob description, keyword, kill-level estimate, wins, flees, deaths, special note |
| Items / sources | 737 | [data/items.jsonl](data/items.jsonl) | Item description, source type, location, price/count and identification text |
| Death rooms | 1,336 | [data/death-rooms.jsonl](data/death-rooms.jsonl) | Every room whose original map SVG was marked as a death room |
| Map frontier markers | 42 | [data/unexplored-exit-rooms.jsonl](data/unexplored-exit-rooms.jsonl) | Rooms explicitly marked with the original SVG frontier class; this is a rendered marker subset, not the total unexplored-exit count |
| Dashboard statistics | 1 | [dashboard-statistics.json](dashboard-statistics.json) | Historical player stats, dashboard top-ten mob wins, passages, and aggregate telemetry |
| Map topology | 46 maps | [maps/ALL_AREA_MAPS.dot](maps/ALL_AREA_MAPS.dot) | Original area graph topology from website-linked map data |
| Visual map exports | 46 areas | [maps/visual/](maps/visual/) | SVG map panels combined into one image per area |
| PNG map screenshots | 124 panels across 46 areas | [maps/screenshots/](maps/screenshots/) | Chromium screenshots of every rendered region/floor panel; [manifest](maps/screenshots/manifest.json) |

## Telemetry preserved

The source site's observational metrics are useful for audit, evaluation, and historical model context. They are preserved as observations and are not asserted to be universal game mechanics or current live state.

- **Room visits:** all 2,587 per-room visit counts are retained.
- **Room danger flags:** original room flags are retained in `flags`. The source's danger flag is preserved separately from the map's death-room marker.
- **Death rooms:** all 1,336 rooms whose original SVG map node used the `danger` class are recorded in `death-rooms.jsonl` and as `death_room: true` in `vnums.jsonl`. The map legend defines these as rooms where the bot died.
- **Area statistics:** all 46 areas retain room counts, unexplored-exit counts, and danger-room counts. The area danger-room total is 1,336.
- **Mob statistics:** all 1,243 mob rows retain kill-level estimates, wins, flees, deaths, and the special `never attack` note where present.
- **Dashboard statistics:** the historical player snapshot retains level, kills, deaths, XP, rooms/areas mapped, currency, deity and favor. The top-ten mob kill table is retained. These player stats are dated 18:21:07 and are explicitly historical, because the later refreshed index page did not expose those fields.
- **Excluded only:** character skill names and learned percentages. These are not included in the world-knowledge archive.

### Aggregate counts from the captured tables

| Metric | Value |
|---|---:|
| Rooms | 2,587 |
| Total room visits | 1,687,213 |
| Rooms with source danger flag | 1,309 |
| Map-marked death rooms | 1,336 |
| Areas | 46 |
| Area danger-room count sum | 1,336 |
| Area unexplored-exit count sum | 144 |
| Mob rows | 1,243 |
| Mob wins | 20,098 |
| Mob flees | 127 |
| Mob deaths | 41 |
| Mobs without a numeric kill-level estimate | 57 |

The danger-flag count and death-room count are distinct source fields; preserve both rather than forcing them to match. Mob-level deaths are separate from the player's historical death count.

## Visual map archive

The website's map legend says red rooms indicate rooms where the bot died and amber markers indicate unexplored exits. The PNG capture workflow preserves those original annotations, along with room geometry, labels and exits. The map SVG exports are vector visuals; the PNGs are actual browser screenshots.

Screenshots are grouped by area under `maps/screenshots/`; the manifest lists each page, panel heading and file. The screenshot workflow is `.github/workflows/capture-cartobot-map-screenshots.yml`.

## Data-quality and integration notes

- Every JSONL record retains its source URL.
- Room exits are preserved as rendered strings, including direction and destination vnum. Unknown/locked exits must not be treated as traversable.
- `death_room` comes from the map's red death-room annotation; `flags` preserves the separate room-table flag field.
- `unexplored_exit_rooms.jsonl` contains only rooms explicitly styled with the SVG `frontier` class (42 in this capture). The area table's unexplored-exit total is 144. Do not conflate the two.
- Kill levels are the source bot's estimates, not authoritative player-level thresholds or verified universal combat formulas.
- This is a dated snapshot, not a claim that every shop, item location, mob, or passage is currently present.
- Reconcile these observations with the existing Squishums SQLite knowledge store before ingestion. Preserve provenance and timestamps, and resolve conflicts rather than overwriting newer live evidence.
- No gameplay code or SQLite knowledge was modified by this archive update.

## Files

- [Initial inventory and capture scope](INITIAL_CAPTURE.md)
- [Machine-readable datasets](data/)
- [Historical dashboard statistics](dashboard-statistics.json)
- [All 46 map topology graphs](maps/ALL_AREA_MAPS.dot)
- [All 46 visual area maps](maps/visual/)
- [All PNG screenshots](maps/screenshots/)
