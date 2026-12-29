# Cartobot website capture — initial inventory

- Source: https://gangien8000.ngrok.app/index.html
- Map: https://gangien8000.ngrok.app/maps/map.html
- Capture date: 2026-12-28 (site-reported state timestamp: 2026-12-28 18:21:07)
- Purpose: source-of-truth snapshot for Squishums evaluation and future autonomous-play integration.
- Status: **PARTIAL / NOT A COMPLETE MIRROR**. This document records all data successfully exposed in the initial crawl, not every row in the large Rooms, Mobs, or Items datasets. Those full datasets and map screenshots remain to be captured.

## Source pages and extraction status

| Page | URL | Site-reported / crawler details | Status |
|---|---|---|---|
| Player dashboard | /index.html | Character summary, known passages, skill table, top-ten most-killed mobs | Text captured below |
| Areas | /areas.html | 46 areas; vnum ranges, room counts, unexplored exits, danger-room counts | Full visible area table captured below |
| Rooms by vnum | /vnums.html | 2,587 rooms; room name, area, exits, flags, visit count | Page confirmed; complete 2,587-row export not captured |
| Mobs | /mobs.html | 1,251 lines in crawler view | Page confirmed; complete records not captured |
| Items | /items.html | 1,925 lines in crawler view | Page confirmed; complete records not captured |
| Interactive map | /maps/map.html | 2,587 rooms; region/floor groupings; amber unexplored-exit rooms and red death rooms | Text inventory captured; map image screenshots not captured |
| Source archive | /cartobot-src.zip | Linked by site navigation | Download endpoint inaccessible to the available fetch/download clients; retry with a browser or direct upload |

## Player snapshot

| Field | Value |
|---|---:|
| Level | 84 |
| Kills | 33,123 |
| Deaths | 76 |
| Experience earned | 128,942,601 |
| Rooms mapped | 2,587 |
| Areas visited | 46 |
| Unexplored exits | 144 |
| Currency | 571 copper |
| Deity | Aer'isalia |
| Favor | loved |

State saved: **2026-12-28 18:21:07**. Page built: **2026-12-28 18:21**.

### Known passages

| Destination | Price | Paid to | From room | Taken |
|---|---|---|---:|---|
| Blackmoor | 1 electrum | drarec | #2207 | yes |
| Myrlith Isle | 1 electrum | umeaf | #50827 | no |

### Skills

| Skill | Learned |
|---|---:|
| common | 100% |
| critical strike | 95% |
| enhanced damage | 95% |
| frenzy | 95% |
| second attack | 95% |
| shield attack | 95% |
| shield block | 95% |
| third attack | 95% |
| warmup | 95% |
| bludgeons | 95% |
| long blades | 95% |
| piercing arms | 95% |
| short blades | 95% |
| fourth attack | 90% |
| disarm | 85% |
| fifth attack | 85% |
| kick | 85% |
| parry | 85% |
| search | 85% |
| sixth attack | 85% |
| pummel | 80% |
| blitz | 76% |
| jab | 76% |
| punch | 76% |
| headbutt | 75% |
| lunge | 74% |
| bash | 73% |
| elbow | 73% |
| punt | 73% |
| shoulder | 73% |
| uppercut | 73% |
| dodge | 70% |
| roundhouse | 70% |
| climb | 51% |
| grip | 38% |
| aggressive style | 17% |
| aid | 17% |
| backstrike | 17% |
| battle tactics | 17% |
| berserk style | 17% |
| call to arms | 17% |
| cook | 17% |
| defensive style | 17% |
| dig | 17% |
| doorbash | 17% |
| dual wield | 17% |
| evasive style | 17% |
| final stand | 17% |
| fix | 17% |
| hitall | 17% |
| mount | 17% |
| rescue | 17% |
| scan | 17% |
| standard style | 17% |
| stun | 17% |
| target | 17% |
| track | 17% |
| wild strike | 17% |
| axes | 17% |
| flexible arms | 17% |
| missile weapons | 17% |
| pugilism | 17% |
| talonous arms | 17% |
| drow | 0% |
| dwarven | 0% |
| elvish | 0% |
| gith | 0% |
| goblin | 0% |
| halfling | 0% |
| ogre | 0% |
| orcish | 0% |
| pixie | 0% |

### Most-killed mobs (dashboard top ten)

| Description | Wins |
|---|---:|
| An orc thief is sneaking around here. | 2,385 |
| A hobgoblin is standing here, eyeing you suspiciously. | 653 |
| A carrion crawler is foraging for food. | 482 |
| A young hobgoblin wanders about muttering. | 474 |
| A boalisk snake slithers towards you. | 455 |
| A traveling merchant stands here. | 448 |
| A lizardman is lurking throughout the area. | 380 |
| A little girl is frolicking about. | 377 |
| An older lady stands here, concerned. | 361 |
| A giant sized ant moves cautiously about the area. | 353 |

## Areas index

The following is the complete area list exposed by /areas.html during this capture. Counts are the site's displayed values.

| Area | Vnum range | Rooms | Unexplored exits | Danger rooms |
|---|---:|---:|---:|---:|
| Town of Blackmoor | 16800–17059 | 256 | 2 | 256 |
| Arravale | 21000–21214 | 198 | 10 | 68 |
| Sands of Fire | 6300–6453 | 152 | 1 | 152 |
| Hobgoblin Keep | 1600–1732 | 126 | 0 | 16 |
| Rock Tunnel Sewers | 90601–90726 | 125 | 0 | 20 |
| Upper Reaches of Apshai | 16300–16426 | 122 | 1 | 4 |
| Tunnels under Orborlon | 1000–1099 | 100 | 0 | 61 |
| Myrlith Plains | 4501–4593 | 93 | 0 | 44 |
| Misty Grove of Draywin | 7000–7121 | 92 | 19 | 92 |
| Orc Holdings | 3100–3198 | 86 | 3 | 86 |
| High Magus Tower | 18000–18095 | 74 | 7 | 12 |
| Empire of Elandra | 70200–70270 | 71 | 0 | 71 |
| Goblin Raiders Camp | 2734–2798 | 65 | 0 | 11 |
| Village of Mistwood | 90801–90887 | 62 | 1 | 0 |
| Isle of Myrlith | 2200–2295 | 60 | 0 | 4 |
| Town of Knat | 80000–80061 | 59 | 0 | 55 |
| Willowland | 9995–10105 | 59 | 22 | 59 |
| Shadow Wood | 6000–6185 | 55 | 17 | 0 |
| Garden, The | 5500–5667 | 50 | 7 | 13 |
| Raylith Mountains | 4000–4049 | 50 | 0 | 50 |
| Lost Civilization | 201–249 | 49 | 1 | 25 |
| Haunted Cliff House | 5100–5199 | 48 | 0 | 13 |
| Towers Pentad | 3701–3924 | 46 | 1 | 9 |
| Scotia | 30000–30087 | 45 | 5 | 37 |
| Undiscovered Sanctuary | 9700–9774 | 44 | 3 | 28 |
| Shadow Wood Forest | 4600–4640 | 40 | 2 | 3 |
| Cloud City of Ouranos | 31000–31039 | 40 | 1 | 1 |
| Valley of the Rose | 4968–5082 | 36 | 1 | 36 |
| Vanisias Vengeance | 9611–9645 | 35 | 1 | 35 |
| Maidens Voyage - Part 1 | 50800–50841 | 32 | 1 | 0 |
| Southern Plains of Tyrith | 10550–10581 | 32 | 2 | 22 |
| Maidens Voyage - Part 2 | 50851–50885 | 31 | 2 | 0 |
| Becklineon Castle | 70100–70150 | 27 | 7 | 27 |
| Kendermore | 14900–14933 | 27 | 5 | 0 |
| Aaralae Chateau | 14100–14188 | 24 | 10 | 24 |
| Cremona Chasm | 61000–61057 | 18 | 0 | 0 |
| Temple of the Moon | 70000–70018 | 18 | 2 | 0 |
| Road Workers Camp | 8000–8011 | 12 | 0 | 0 |
| Village of Elaevyan | 1909–1931 | 11 | 6 | 0 |
| Blackmoor Manor | 400–409 | 9 | 2 | 0 |
| Wolves Den(White Wolf HQ) | 55000–55001 | 2 | 0 | 0 |
| Old Citadel Ruins | 1197–1198 | 2 | 1 | 2 |
| The Arena | 270–270 | 1 | 0 | 0 |
| Karnays Reconciliation | 42000–42000 | 1 | 0 | 0 |
| Limbo | 2–2 | 1 | 0 | 0 |
| Daikomu | 27517–27517 | 1 | 1 | 0 |

## Map inventory

The map page identifies:
- 2,587 rooms mapped.
- 111 rooms with unexplored exits, colored amber.
- Red rooms indicate locations where the bot died.
- Hovering a room reveals its name and contents.
- Up/down triangles represent vertical exits.

The text page groups the map into regions and floors. These groups are a map index, not screenshots or a replacement for the original interactive map. **No screenshot files are included in this initial capture.**

## Example room records observed

| Vnum | Name | Area | Exits | Flags | Visits |
|---:|---|---|---|---|---:|
| 2 | Limbo | Limbo | none shown | none shown | 10 |
| 201 | Mystical Portion of a Tropical Forest | Lost Civilization | south → #202; northwest → #2267 | none shown | 2,847 |
| 202 | Mystical Portion of a Tropical Forest | Lost Civilization | north → #201; south → #203 | danger | 2,713 |
| 204 | Overgrowth in the Gardens | Lost Civilization | north → #203; east → #205; south → #208; west → #206; southeast → #207; southwest → #209 | danger | 2,759 |
| 249 | Under an Ancient Temple | Lost Civilization | north → ? (locked); up → #248 | danger | 518 |
| 270 | Arena Gate | The Arena | south → #16857 | no-fight | 2 |

## Autonomous-play data requirements

For full ingestion, retain both raw source records and normalized records. Recommended stable keys:
- Rooms: `vnum`
- Areas: canonical area name plus source vnum range
- Mobs: stable source ID if exposed; otherwise preserve exact source key and description
- Items: stable source ID if exposed; otherwise preserve exact source key and name
- Exits: `from_vnum`, `direction`, `to_vnum`, `state` (known, unexplored, locked, one-way, etc.)

Do not infer safety solely from a room's visit count. Preserve source flags (danger, no-fight, locked exits), death annotations, and unexplored-exit markers as distinct facts. Track source timestamp and provenance on every snapshot. Historical repo snapshots must not be overwritten by this live snapshot.

## Remaining capture work

1. Export all 2,587 room rows, including all exits, flags, visits, and area references.
2. Export all mob records and all item records, retaining every field and exact text.
3. Capture the interactive map in screenshots at useful zoom levels and, if the map has layers/filters, one screenshot per relevant layer/state. Record screenshot-to-region/floor correspondence.
4. Download and inspect `cartobot-src.zip`; preserve the original archive and its checksum.
5. Compare extracted records against the existing Cartobot data in Squishums; report conflicts instead of overwriting.
6. Add machine-readable JSON/JSONL plus human-readable Markdown and validate counts, unique IDs, and exit references.

## Provenance and limitations

This is a dated, partial web crawl of the public-facing pages. The source server's data may change. The crawl did not execute the map's interactive JavaScript or save visual screenshots, and it did not obtain the linked ZIP archive. Therefore this commit must not be treated as a complete data export or as a gameplay-ready navigation model.
