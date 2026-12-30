# Cartobot Reference Implementation — Integration Notes

## Authoritative source and provenance

The authoritative Cartobot reference for this work is the user-provided Library archive **cartobot-src (3).zip**, not the older embedded bundle or the repository's fallback copy.

- Exact Library archive: `cartobot-src (3).zip`
- Archive size: 228,548 bytes
- Archive SHA-256: `23fa681d32e48fb683243a11c573c7abf35ce71676510c53c0703381f0c93fee`
- Members: six files; no directory entries.
- `cartobot/dodbot.py`: 457,969 bytes, 8,377 lines, SHA-256 `55c33865c5026f8f42b7eb7bce53c82b1318ce0746c2399e4795c69e64567a05`
- `cartobot/README.md`: 215,357 bytes, 1,637 lines, SHA-256 `539d838954eaa1e5c8c2599902b4f2bea503889d72bfc8c060a313fd7203c9ca`
- Other members: `render_map.py`, `html_pages.py`, `quotes.py`, and `html.sh`.

As of PR #14 commit `4a9c2ee270656afd4a24fc4d0b6af71db13119ca`, the tracked `cartobot/dodbot.py` and `cartobot/README.md` have been replaced with the exact source-(3) members. The other four files already matched and were left byte-for-byte unchanged. `tests/test_cartobot_source3_provenance.py` now pins the byte sizes and SHA-256 hashes of all six members. The authoritative ZIP remains in the user's Library; only its extracted source files are tracked in Git.

## Non-negotiable data contract

There are **zero source importers** in the Squishums runtime or CI pipeline. Do not add a Cartobot importer, Egg/help importer, SLIST importer, archive extractor, web snapshot importer, DB builder, startup seed, or synchronization manager. The runtime opens and queries an already-populated database. Live observation capture (for example, recording the active character's observed SLIST) is distinct from importing static repository/source archives and may remain only where it is part of normal gameplay observation.

A missing or incomplete operational database is a preflight failure. Do not repair it by importing, seeding, downloading, rebuilding, or silently substituting another source. The current Git checkout does not contain the owner-supplied operational database, and no current operational DB has been verified in this environment. A repository-index CI artifact is not an operational gameplay database.

## Cartobot source (3) behavior map and Squishums comparison

The source locations below refer to the exact 8,377-line `dodbot.py` member in source (3). Squishums counterparts are identified for audit; a matching module name or a passing unit test alone does not prove equivalent live behavior.

| Behavior | Cartobot source (3) | Squishums counterpart | Current assessment |
|---|---|---|---|
| Room graph and pathfinding | `WorldMap.path_to` 662–720; `WorldMap.passable` 652–660; `Bot.localize` 1315–1412; `Bot.walk` 1582–1626 | `mapper.py`, `crawler.py`, `parser.py`, `command_gate.py` | Partial. Map/catalogue rows are not proof that all exits are locally verified or safely traversable. |
| Combat target selection and fight loop | `Bot.prey_ok` 2739–2900; `Bot.pick_target` 2902–2918; `Bot.fight` 2937–2984; `Bot.fight_loop` 2986–3386 | `combat.py`, `hunting.py`, `command_gate.py` | Partial. Offline tests do not prove live kill selection, multi-mob handling, flee thresholds or XP efficiency. |
| Vendor stock and purchase location | `Bot.shop_food` 5541–5550; `Bot.shopping_trip` 5094–5165 | `PersistentKnowledgeStore.search_shops` in `repository_index_adapter.py`; `TaskPlanner._build_decision_knowledge_context`; `survival.py` | Partial — planner context now preserves historical vendor locations/items separately even when normalized live shop tables are populated (`historical_shops` / `historical_shop_items`); operational `shops` / `shop_items` remain unchanged and take precedence for execution. Historical shopkeeper identity is unavailable; archived records authorize neither travel nor purchase. The survival executor still does not consume these hints. Remaining integration: scout only locally reconciled candidate rooms, identify a live seller, issue `list`, parse current stock/price, then verify the purchase result before updating inventory/state. |
| Hunger and food recovery | `Bot.stock_up` 4217–4229; `Bot.handle_hunger` 5897–6005; `Bot.shop_food` 5541–5550 | `SurvivalPlanner.satisfy_hunger` in `survival.py`; orchestration in `orchestrator.py` | Implemented offline with an explicit user-priority override: inventory food → safe room food → Hilorex when present and affordable → practiced Create Food when class/level/practice/MinPos/style/mana permit → local shop → cooked body part → safe remote resupply. This deliberately does not copy Cartobot's shop-before-spell ordering. Live transaction and starvation recovery remain unverified. |
| Thirst and water | `Bot.handle_thirst` 4098–4105; `Bot.water_source` 4040–4049; `Bot.drink_here` 4051–4072; `Bot.water_known` 4074–4077 | `SurvivalPlanner.satisfy_thirst`, water-container helpers and remote resupply in `survival.py` | Partial. Requires verified source routes, container behavior and live state deltas. |
| Rest, healing and sleep safety | `Bot.rest` 3669–3799; `Bot.sleep_until_healed` 3834–3913; `Bot.is_healer_room` 3915–3919; `Bot.is_haven` 3921–3923 | `SurvivalPlanner.compute_rest_threshold`, healing and hazard logic in `survival.py`; task selection in `orchestrator.py` | Partial. Must preserve the user's correction that asleep characters cannot cast and that spell MinPos is decisive. Resting is not sleeping. |
| Shop transactions and supplies | `Bot.buy_exact` 4904–4916; `Bot.shop_here` 4918–4945; `Bot.shopping_trip` 5094–5165 | `survival.py`, `catalogue.py`, `equipment.py`, shop/catalogue DB queries | Partial. Runtime shop tables must already be populated; a code path is not proof of actual shop stock, price, merchant cash or reset behavior. |
| Equipment, identification and regear | `Bot.identify` 4338–4391; `Bot.weapon_score` 4414–4417; `Bot.gear_trip` 4738–4886; `Bot.regear` 6213–6239 | `equipment.py`, `catalogue.py`, `survival.py` | Partial. Compare exact class/stat restrictions, slot conflicts, merchant inventory and post-death recovery. |
| Practice and skill progression | `Bot.handle_practice` 6012–6067; `Bot.refresh_skills` 6083–6093 | `skills.py`, `db.evaluate_skill_usability`, `db.character_has_usable_skill` | Offline rule path strengthened: class SLIST MinPos and required style are now the authoritative fallback when the character-specific practice row omits them. Regression coverage verifies a standing-only Create Spring is blocked while fighting. Complete 13-class/level 1–100 SLIST DB coverage is not verified. |
| Death, corpse and recovery | `Bot.retrieve_corpse` 6310–6332; `Bot.on_death` 6436–6493 | corpse/recovery functions in `survival.py`, lost-corpse regear in `equipment.py`, orchestration | Partial. Needs actual corpse decay, room access, inventory loss and repeated-death evidence. |
| Grind and progression | `Bot.grind` 7102–7674; `Bot.target_trip` 6964–7009; `Bot.fight_target` 7011–7033 | `planner.py`, `hunting.py`, `area_readiness.py`, `combat.py` | Partial. No claim of level 1→100 completion or efficient progression is accepted without live checkpoints and XP/state evidence. |
| Banking and currency | `Bot.bank_balance` 7705–7717; `Bot.bank_cmd` 7719–7729; `Bot.bank_trip` 7731–7787; `Bot.coins_by_type` 7808–7811 | economy/currency and supplies logic in `survival.py`, `equipment.py`, database currency state | Partial. Respect the user-reported rule that gold cannot be stored in bags; verify denomination conversions and bank operations live. |
| Recall and travel | `Bot.recall_ready` 7994–7995; `Bot.supplicate_recall` 7997–8030; `Bot.try_voyage` 8032–8196; `Bot.try_gates` 8198–8225 | recall and resupply routing in `survival.py`, `mapper.py`, `planner.py` | Partial. Cartobot's deity supplication is not the same as the Word of Recall spell. Preserve the user's report that Word of Recall succeeds at resting and fails asleep, subject to the exact spell SLIST MinPos. |

## User-supplied corrections that take precedence over Cartobot defaults

See `GAME_MECHANICS.md` for the full USER-REPORTED list and verification state. Particularly important: Word of Recall versus sleeping position; Create Spring and every other spell's actual class SLIST MinPos/style; Create Food's class/practice availability; identify for items versus consider for mobs; Bark Skin targeting/effect; traps versus object traps; the corrected 20% spell-success cap; Hilorex food cost; and currency/bag behavior. User-reported claims are not promoted to server-verified facts without source or live evidence.

## What is not proven

- The authoritative source (3) has been hashed and inspected, but the complete function-by-function Cartobot-to-Squishums reconciliation is not finished.
- No complete operational database is available in the current Git checkout/environment. The prior CI repository-index artifact had incomplete/empty core gameplay tables and is not a substitute.
- No complete 13-class, level 1–100 SLIST corpus, help corpus, quest/shop/trainer corpus, or source-to-runtime provenance has been verified in the current operational DB.
- No live end-to-end progression, level-100 checkpoint, remort, or second-class restriction test has been completed in this environment.

## Required next evidence

1. Verify the owner-supplied operational database as-is, read-only, including SQLite integrity, schema, exact row counts and source hashes. Fail closed if absent or incomplete.
2. Verify each required help, SLIST, quest, shop, trainer, map and Cartobot source claim is already present in that DB with provenance. Do not import it.
3. For every behavior row above, record exact source (3) function/line range, exact Squishums function/line range, state inputs, command sequence, response parser, failure/recovery path, regression scenario and live evidence.
4. Run evidence-derived offline tests against the real BotBrain and isolated test DB, then perform live gameplay checkpoints through level 100 and remort. Never substitute simulated success for live evidence.
