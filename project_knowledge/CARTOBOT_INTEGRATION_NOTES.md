# Cartobot Integration Notes

## Authoritative source

- **Current source:** `cartobot-src (3).zip` at the Squishums repository root.
- **Upstream branch:** `dolphinesquidhunter-star-Knowledge`.
- **Source commit:** `a4fbc227ed88bfe68f9054c18f55e07f0b36a260`.
- **Git blob:** `9026a82204a4a85fb9b59ad85bef33e1512c68e0`.
- **SHA-256:** `23fa681d32e48bf683243a11c573c7abf35ce71676510c53c0703381f0c93fee`.
- **Archive size:** 228,548 bytes.
- **Archive members:** `cartobot/dodbot.py`, `cartobot/README.md`, `cartobot/render_map.py`, `cartobot/html_pages.py`, `cartobot/quotes.py`, `cartobot/html.sh`.

This archive is the sole current Cartobot source reference for Squishums. Cartobot (1), older ZIPs, extracted old `cartobot/` files, and `cartobot_source_bundle_1__4dd07eea.txt` are retired and must not be used as current sources. Historical reports may cite them only when explicitly labelled historical.

## Squishums integration boundary

- `dod_bot_pkg/cartobot_importer.py` parses the source ZIP in memory and imports extracted claims with Cartobot provenance. Imported claims must remain non-empirical and unverified locally until Squishums independently observes them.
- The archive is reference material. Do not execute Cartobot's bot, telnet loop, owner commands, or parallel command infrastructure. Squishums must retain CommandGate as the sole live command execution path.
- Cartobot source and Cartobot world/site captures are separate. Preserve `knowledge/cartobot/site-capture/2026-12-28/` as captured world data, not as an alternative code source.
- Tests must load the authoritative ZIP with `parse_cartobot_zip_bytes`; they must not silently read stale extracted sources or text bundles.
- On a future Cartobot update, replace this single archive only after recording its upstream commit, Git blob SHA, byte size and SHA-256; update this note and rerun importer/parser tests.
