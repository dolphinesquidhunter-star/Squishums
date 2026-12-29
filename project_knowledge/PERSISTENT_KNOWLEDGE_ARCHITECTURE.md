# Persistent local knowledge architecture (Issue #2, Phase 2)

## Objective

Squishums must start with a durable, queryable local knowledge base. It must not depend on a manual import step, a remote Cartobot website, a live MUD connection, or a network service to remember what it has already learned. The canonical runtime store remains the existing SQLite `dod_master.db`; this work does not introduce a second database or replace BotBrain, KnowledgeManager, WorldIntelligenceEngine, or the existing subsystem managers.

## Startup contract

1. Resolve the configured local SQLite path using the existing configuration rules.
2. Open the existing database and run its existing schema migrations and integrity checks.
3. Before the bridge begins accepting gameplay sessions, run the local-only knowledge bootstrap.
4. Import the checked-in Cartobot archive through an idempotent, SHA-256 keyed importer.
5. Reuse the existing egg/help, class-skill, player-knowledge, empirical-seed, Cartobot-source and WorldIntelligence synchronization paths. Do not duplicate their domain tables or invent new command definitions.
6. Keep remote Cartobot synchronization separate and optional. It is never required for startup or offline decisions.
7. Continue to use the existing CommandGate as the sole outbound command path. Loading knowledge never sends a MUD command.

If the local bootstrap fails, the bot records an explicit degraded/error status and logs the failure. It must not silently report the corpus as ready. The existing bridge, kill switch, CommandGate, session isolation and emergency stop behavior remain authoritative.

## One-store data model

The SQLite database contains the canonical structured runtime tables plus repository evidence tables:

- `cartobot_repository_sources`: source path, SHA-256, byte size, unit count/type, importer version and snapshot.
- `cartobot_repository_records`: exact JSON source records for areas, rooms, mobs, items, death rooms, unexplored-exit markers and dashboard snapshot, with original source path/URL.
- `cartobot_repository_map_assets`: exact bytes of every map DOT, SVG and PNG screenshot, with content hash, area, panel/heading and source URL.
- Existing `cartobot_areas`, `cartobot_rooms`, `cartobot_exits`, `cartobot_mobs`, `cartobot_items` and `cartobot_passages`: normalized data for existing Cartobot consumers.
- Existing `help_topics`, verbatim help captures, `hlist_manifest`, `skills`, `knowledge_claims`, `knowledge_evidence`, `knowledge_contradictions`, `discovery_facts`, `rooms`, `room_exits`, `mobs`, `items`, and other gameplay tables: the established knowledge and runtime model.
- Cartobot-discovered items are also exposed in the existing `items` catalogue as `needs_review=1` discovery leads. The equipment manager already blocks review-required items. If an item of the same name already exists locally, the archive importer leaves it untouched so historical text cannot downgrade an identified item.

Repository records and binary assets are retained separately from normalized rows so normalization never destroys source evidence. The source ledger is content-addressed; identical source sets do not repeatedly import. Changed sources are reprocessed without deleting prior empirical evidence.

## Cartobot archive coverage

The 2026-12-28 archive is treated as historical observational evidence, not as a source of timeless game rules:

| Source | Captured scope | Runtime treatment |
|---|---:|---|
| Areas | 46 | Normalized area rows and original source records |
| Rooms | 2,587 | Room topology, visits, raw flags and source record |
| Mobs | 1,243 | Kill-level estimates, wins, flees, deaths and notes |
| Items/sources | 737 | Location, acquisition method, price/count and identify text |
| Death-room markers | 1,336 | Separate source dataset; exposed as archive telemetry, not conflated with raw room flags |
| Unexplored-exit markers | 42 | Separate rendered-marker subset; not confused with area aggregate of 144 |
| Dashboard | 1 dated snapshot | Historical player statistics and aggregate telemetry |
| Topology | 46 area maps plus aggregate map | Parsed topology plus original DOT assets |
| Visual exports | 46 SVGs | Original vector assets retained |
| Screenshots | 124 panels | Exact PNG bytes retained in SQLite for offline retrieval |

The 1,309 source danger flags and 1,336 map death-room markers are distinct. Town of Blackmoor's source danger classification is retained in the raw evidence records even though the existing importer deliberately suppresses its dangerous-room count in the combat-facing Cartobot area table. Mob kill-level values remain estimates; wins/flees/deaths are historical Cartobot telemetry, not character-independent combat guarantees. Dashboard player statistics remain explicitly dated historical values.

## Knowledge trust and decision rules

- Help documentation, source-code analysis, Cartobot observations, historical logs, user corrections, live observations and verified mechanics remain distinct evidence classes.
- Original source records, hashes and line/record provenance must be retained.
- Conflicts are preserved and linked; do not silently overwrite live observations with older external data.
- Unknown, locked and incomplete exits are not traversable.
- Cartobot kill levels and danger/death markers are risk indicators, not authoritative universal thresholds.
- Item source/location/identify text is discovery information, not proof that an item is currently obtainable, wearable, safe, or better than equipped gear.
- Equipment decisions must continue to use existing identification, class/race restrictions, slot legality, full-set scoring and safety gates.
- Consumables and commands not sufficiently verified remain blocked from autonomous use.
- Screenshots and DOT/SVG maps are retained as retrievable offline evidence. Visual presence alone does not establish a confirmed live exit.

## Runtime access

The archive importer exposes:
- `get_repository_records(db, dataset, ...)` for exact source-backed records.
- `list_repository_map_assets(db, area_slug=..., asset_type=..., include_content=True)` for offline map assets.
- `get_historical_dashboard_snapshot(db)` for the dated dashboard snapshot.
- `get_repository_knowledge_status(db)` for import status and coverage.

The established Cartobot intelligence view is enriched with archive death-room markers, visit counts, raw flags, historical dashboard values and map-asset metadata. Consumers can still use the existing normalized Cartobot tables.

## What this phase proves—and does not prove

This phase adds automatic local bootstrap and durable storage for the dated Cartobot world archive. It does **not** claim that every line of every repository log/help file has been semantically dispositioned, that every useful fact has been exercised through a gameplay decision, or that the bot is live-verified. Those remain explicit Issue #2 acceptance criteria tracked by the source inventory, disposition ledger, runtime traces and evidence-derived replay tests.

The next integration work must connect each useful claim to the exact retrieval API and planner/decision consumer, then exercise it through the actual BotBrain path with outbound commands intercepted. Full source-accounting and functional-integration percentages must remain separate and must not be inferred from import counts.


## Phase 2B — archive evidence reaches autonomous decisions

The archive is no longer only queryable storage. These existing decision paths now consume it:

- `get_repository_room_telemetry(db, vnums=...)` returns separate, provenance-labelled visit counts, source flags, death-room markers and unexplored-exit markers.
- `HuntingManager._forbidden_room_keys()` attaches those observations to room candidates without rewriting local `rooms.dangerous` or turning an archive marker into a live-verified hazard.
- `HuntingManager.find_target_spawn_locations()` and `find_mob_room_destination()` apply a substantial risk penalty to historical death rooms and a small familiarity bonus to rooms with archived visit evidence.
- `find_shortest_path(..., repository_death_room_penalty=...)` allows hunting routes to prefer an alternate corridor around a historically marked death room. The default remains zero so unrelated navigation behavior is unchanged; escape and other callers retain their existing semantics.
- `get_repository_mob_prior(db, mob_name)` performs exact keyword/name matching only. `BossEngine.compute_mob_danger()` uses archive kill-level/win/flee/death data as a weak historical prior only when local mob level/consider data is absent; local observations take precedence and archive values are not written into the live `mobs` table.
- `TaskPlanner._build_decision_knowledge_context()` includes compact archived room evidence, active-target mob priors and nearby item discovery leads. Item leads are explicitly marked `equip_eligible=false`; the existing identification/restriction/equipment safety gates remain authoritative.

The new tests exercise archive retrieval, hunting metadata, death-room route selection, and historical mob danger priors. These are offline decision-path tests, not proof of live-game mechanics or full autonomous end-to-end operation.
