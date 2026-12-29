# Dawn of Demise website capture — inventory

This archive separates reusable world data from the original Cartobot dashboard's historical telemetry. No Cartobot source-code archive is included. Skill names and learned percentages are intentionally excluded; the requested visit, combat, danger, death-room and mob-estimate observations are retained.

Source: https://gangien8000.ngrok.app/
Capture date: 2026-12-28

## World datasets and preserved observations

- 46 areas, including room counts, unexplored-exit counts and danger-room counts.
- 2,587 rooms, including room names, area assignments, exits, original flags, visit counts, death-room markers and map frontier markers.
- 1,243 mob records, including kill-level estimates, wins, flees, deaths and special notes.
- 737 item/source records with source type, location, price/count and available identification text.
- 1,336 death rooms identified from original map SVG red markers.
- Historical dashboard statistics including player level, kills, deaths, XP, top-ten mob wins, and aggregate room/mob statistics.
- Original topology data for all 46 area maps.
- 46 SVG visual map exports and 124 Chromium PNG screenshots covering all rendered region/floor panels.

## Explicitly excluded

Character skill names and learned percentages. No source-code ZIP was included. Other player and bot telemetry is retained in a dated, source-labelled snapshot, not treated as timeless world knowledge.

## Navigation

See [README.md](README.md) for dataset fields, provenance, aggregate counts and integration cautions. Machine-readable records are in [data/](data/); historical player/dashboard totals are in [dashboard-statistics.json](dashboard-statistics.json); maps and screenshots are in [maps/](maps/).
