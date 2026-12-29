# Persistent local knowledge architecture (Issue #2, no-import runtime)

## Non-negotiable runtime contract

Squishums opens one persistent local SQLite database (`dod_master.db`) and makes decisions from the records already stored there. The brain must not need an importer, source-file scan, crawler, remote Cartobot service, or MUD help crawl to acquire its starting knowledge.

- The local SQLite database is the operational source of truth.
- The BotBrain opens that database before accepting bridge sessions.
- SQLite schema creation/migrations may create missing tables and columns; they do not populate game knowledge from repository files.
- Startup performs a read-only domain-count/coverage inspection. It does not parse `egg.txt`, logs, slist captures, Cartobot bundles, JSONL, DOT, SVG or PNG source files.
- Startup does not invoke `assimilate_repository_knowledge`, `import_cartobot_repository_archive`, `egg_importer`, `cartobot_importer`, or `import_slist_capture`.
- Startup does not issue `help <class>` or `areas` commands to acquire baseline knowledge.
- Remote Cartobot sync is not a prerequisite for startup or gameplay.
- Existing live observation and learning systems may add newly observed facts to the same database during gameplay. This is learning from the running game, not a prerequisite corpus import.
- The same database is used by KnowledgeManager, WorldIntelligenceEngine, mapper, hunting, survival, combat, equipment, skills, quests, supplies and TaskPlanner. No second runtime knowledge store is introduced.

An empty or partially populated database is not treated as ready: the brain reports exact missing domains and blocks autonomous start. Readiness requires populated help topics, archived help bodies, the hlist manifest and command registry; all 13 distinct classes; core skill/world/item domains; at least 46 areas, 2,587 rooms, 1,243 mobs, 737 items, 5,991 source records, 124 screenshot panels, 46 SVGs and 46 DOT maps in the local database.

## Local database contents

The canonical database must retain both normalized decision-ready data and the original source evidence needed to explain it.

Core gameplay knowledge:
- Help topics and full help bodies, aliases, hlist/command captures and command semantics.
- All 13 class profiles, class-specific skill/spell unlocks and level/practice requirements.
- Areas, rooms, exits, topology, conditional/locked/incomplete exit state, and map observations.
- Mobs, mob levels/consider evidence, encounter outcomes, kill/death/flee statistics and danger assessments.
- Items, identify text, structured stats, acquisition sources, prices, restrictions, slots and equipment history.
- Character state, progression, quests, lessons, discoveries, contradictions, evidence provenance and learned outcomes.
- Cartobot historical room/mob/item/passages data, visit counts, death-room markers, unexplored-exit markers and dated dashboard statistics.
- Exact original map DOT/SVG/PNG bytes, including all map screenshots, where present in the persistent database.

The schema includes:
- Existing runtime tables such as `help_topics`, `skills`, `rooms`, `room_exits`, `areas`, `mobs`, `items`, `knowledge_claims`, `knowledge_evidence`, `knowledge_contradictions`, `discovery_facts` and related gameplay tables.
- `cartobot_areas`, `cartobot_rooms`, `cartobot_exits`, `cartobot_mobs`, `cartobot_items` and `cartobot_passages`.
- `cartobot_repository_sources`, `cartobot_repository_records` and `cartobot_repository_map_assets` for exact source provenance and binary map retention.

The repository evidence tables are now part of the core `SCHEMA_SQL` in `dod_bot_pkg/db.py`. They are available in every database created or opened by the brain; their presence does not mean the records have been populated.

## Archive snapshot and trust rules

The 2026-12-28 Cartobot archive records the following captured scope:

| Source | Captured scope |
|---|---:|
| Areas | 46 |
| Rooms | 2,587 |
| Mobs | 1,243 |
| Items/sources | 737 |
| Death-room markers | 1,336 |
| Unexplored-exit markers | 42 |
| Dashboard | 1 dated snapshot |
| DOT topology maps | 46 area maps plus aggregate map |
| SVG exports | 46 |
| PNG screenshot panels | 124 |

These figures describe the repository snapshot, not verified row counts in every user's local database.

- Historical Cartobot observations, help documentation, user corrections, live observations, inferred mechanics and verified mechanics remain separate evidence classes.
- Preserve source path, source URL, source hash, snapshot date and record identity.
- Conflicts remain visible; old archive data must not overwrite newer live facts.
- Death-room markers and source danger flags are distinct evidence.
- Mob kill-level estimates and encounter counts are historical priors, not universal guarantees.
- Item source/location/identify text is a discovery lead, not proof an item is currently obtainable, safe, wearable or better.
- Existing equipment, consumable, class/race, slot, identify and CommandGate safety checks remain authoritative.
- Map images and DOT/SVG assets are reference evidence; a visual line alone does not prove a currently traversable exit.

## Runtime access and decisions

Runtime consumers query the same open database:
- `get_repository_records(db, dataset, ...)` retrieves exact archive records.
- `list_repository_map_assets(db, ...)` retrieves retained map assets.
- `get_historical_dashboard_snapshot(db)` retrieves the dated statistics snapshot.
- `get_repository_room_telemetry(db, vnums=...)` exposes visit counts, source flags, death-room and unexplored-exit markers as archive evidence.
- `get_repository_mob_prior(db, mob_name)` exposes an exact-match historical mob prior.
- Hunting uses archive room telemetry as advisory target/route scoring; it does not rewrite live room danger.
- Boss danger uses archived mob statistics only as fallback evidence when current local level/consider evidence is absent.
- Planner context can expose archived room, mob and item discovery evidence; historical item leads are never equip-eligible by themselves.

`BotBrain.inspect_persistent_knowledge()` is a read-only startup check. It reports per-domain row counts, missing required domains and required-domain coverage. It does not populate any table. Autonomous start is blocked unless every required knowledge domain is populated.

## Important packaging gap — not yet complete

The repository's `.gitignore` excludes `*.db`, and this branch does not contain a pre-populated `dod_master.db` artifact. Therefore, removing runtime importers does not magically place the checked-in source corpus into a brand-new database. Existing local databases retain their stored knowledge; a fresh installation currently reports missing/empty domains until a pre-populated database is supplied.

The remaining deliverable is a versioned, pre-populated SQLite database distributed alongside the bot (or installed as the user's existing local database) with all accepted repository knowledge already resident. The bot must only open that database. It must not build it from source files on launch. This PR does not claim that this database artifact has been produced or that all archive records are present in every local database.

## What this phase proves—and does not prove

This phase removes repository/help/class/Cartobot importer execution from the BotBrain startup and login-startup paths, adds read-only local database coverage inspection, and makes archive evidence tables part of the canonical schema. It also connects available archive evidence to hunting, routing, danger and planning decisions.

It does not yet prove that a fresh checkout includes a populated database, that every source unit has been semantically dispositioned, or that every useful fact has been exercised through safe offline replay. Live verification remains separate. Issue #2 stays open until the database artifact, source accounting, functional integration, offline replay and explicitly authorized live verification meet their acceptance criteria.