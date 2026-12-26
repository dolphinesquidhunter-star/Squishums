# Cartobot Reference Implementation — Integration Notes

## Purpose
Cartobot is a working reference implementation and must be treated as executable behavioral evidence, not just another text corpus. Recover its useful algorithms, command priorities, prerequisites, recovery paths, state handling, and safeguards; compare actual behavior with Squishums and explain every divergence.

## Known reference behavior reported from prior project review
These are leads to verify against the current authoritative Cartobot source bundle, not substitutes for inspecting it:
- Hunger handling prioritizes carried food, then Hilorex/Avatar food for one copper, then shops, with class food spells considered according to availability and context.
- Survival needs are intended to take priority over combat, training, exploration, and grinding when urgent.
- Healing, fleeing, corpse recovery, and loot handling have existing logic worth comparing.
- Cartobot data was previously reported imported as 37 areas, 2,291 rooms, 5,858 exits, approximately 997 mobs, and 601 items. These are historical snapshots, not guaranteed current counts.
- User reports a newer Cartobot source bundle and egg/help corpus were supplied. Verify which source version is authoritative and whether the newest bundle is present in the repository.

## Required comparison
For every useful behavior, record Cartobot source path and exact function/line range; preconditions, state inputs, decision priority, commands, expected response, recovery path, safeguards; corresponding Squishums implementation and classification (complete, partial, missing, incorrect, incompatible, intentionally excluded); exact evidence for adaptation/exclusion; and an evidence-derived scenario exercising the real Squishums brain.

Do not equate matching function names or copied comments with equivalent behavior. Do not wholesale copy incompatible code. Adapt proven behavior into the existing architecture without duplicating managers or frameworks.

## High-value comparison leads
- Compare Cartobot hunger/food policy with Squishums `survival.py`; prior review found Squishums attempted class food creation before checking the Avatar at Hilorex.
- Compare Cartobot command/response handling with Squishums parser, orchestrator, and CommandGate.
- Compare Cartobot shop/economy logic with merchant acceptance, per-item limits, merchant cash, and reset observations.
- Compare Cartobot healing/flee/corpse/loot logic with the corresponding Squishums runtime path.
- Verify imported data has actual runtime consumers; imported map/catalogue data alone is not behavioral integration.

A complete current-source Cartobot-to-Squishums reconciliation has not yet been established. Populate the comparison ledger with exact source locations and test evidence.

## Current Verified Provenance & Assimilation Update (Non-Git Workspace Snapshot)
- **Dual Cartobot Sources Reconciled**:
  - Embedded bundle in `dod_bot_pkg/cartobot_bundle.py`: `dodbot.py` (`6,429` lines) + `README.md` (`1,239` lines), world JSON (`37` areas, `2,291` rooms, `5,858` exits, `997` mobs, `601` items).
  - Newer on-disk sources: `/cartobot/dodbot.py` (`8,544` lines via `wc -l`) and `/cartobot/README.md` (`1,667` lines).
  - `dod_bot_pkg/cartobot_importer.py` (`cartobot_bundle_importer_v2.2`) now supplements default bundle imports via `supplement_sections_from_disk_cartobot()` and extracts the `8,544`-line deltas into `knowledge_claims`.
- **Verified Behavioral Integrations into Active Squishums Runtime**:
  - **Hunger & Fig/Avatar Handling** (`dod_bot_pkg/survival.py`): `"fig"` is in `FOOD_KEYWORDS`; `SLEEP_HAZARD_RE` detects poison ticks (`you feel very sick`, `you shiver and suffer`) so sleeping characters wake immediately instead of idling under poison DoT.
  - **Killtrack Formula & SMAUG Ring Parity** (`dod_bot_pkg/hunting.py`): `compute_killtrack_size(level)` implements `max(2, min(25, (level + 3) * 25 // 100))` and tracks distinct mob kinds with per-kind counts up to `50` in FIFO order matching SMAUG `pcdata->killed`.
  - **Warmup Cooldown & Expiry + Poison Debuff Tracking** (`dod_bot_pkg/combat.py`, `dod_bot_pkg/skills.py`): `use_frenzy_warcry` integrates `"warmup"` (`4h` cooldown on `"rigorous warm-up"`, `60s` on `"cramps"`), and `"muscles have cooled down"` clears both the active buff and `skills:warmup` cooldowns.
  - **Negative Weapon Filtering & Quest Level Gating** (`dod_bot_pkg/equipment.py`, `dod_bot_pkg/planner.py`): `equip_if_upgrade` and `build_gear_wishlist` block weapons with `(hitroll + damroll) < 0` when already wielding, and catalog quest reward goals require `suggested_level <= char_level`, `puzzle_solvable`, and `not needs_review`.
  - **Class-Isolated `slist` Parsing & Startup 13-Class Preload** (`dod_bot_pkg/parser.py`, `dod_bot_pkg/crawler.py`, `dod_bot_pkg/brain.py`, `dod_bot_pkg/skills.py`): Wrapped multi-class `slist` output and `Class: <name>` isolation keep class skill tables uncontaminated; `BotBrain.assimilate_repository_knowledge()` idempotently preloads all 13 DoD classes from `2026-12-20#23-05-18.txt` gated by SHA-256 ledger (`slist_capture_import_ledger`).
- **Sprint 1–5 Source Precedence & Cartobot Behavioral Integrations (`2026-12-26`)**:
  - **`Cartobot (3)` Blocker Explicitly Recorded**: `resolve_cartobot_bundle_path()` and `cartobot_3_source_status()` (`dod_bot_pkg/cartobot_importer.py`) now check `cartobot-src (3).zip` / `cartobot/cartobot-src (3).zip` FIRST, ahead of embedded/disk fallbacks. On the current workspace disk, `cartobot-src (3).zip` is **absent** (`cartobot_3_present=False`, `cartobot_3_status="absent_on_disk_using_fallback"`), so `/cartobot/dodbot.py` (`8,544`L), `/cartobot/README.md` (`1,667`L), and `cartobot_source_bundle_1__4dd07eea.txt` remain active fallbacks tracked via `effective_source_hash`.
  - **Permanent Light Protection** (`dod_bot_pkg/survival.py`, `dod_bot_pkg/equipment.py`): `is_burnable_light_name()` and `is_permanent_light_name()` protect lasting lights (`Eye of Hilorex`, `everburning`, `sunstone`, etc.) from displacement by burnable `torch`/`candle`/`lantern` in both `ensure_light_equipped()` (`action="permanent_light_protected"`) and `equip_if_upgrade()` (`reason="permanent_light_protected"`).
  - **Deity Favor Hysteresis & Easy-Prey Kill+Sac Routing** (`dod_bot_pkg/survival.py`, `dod_bot_pkg/bosses.py`, `dod_bot_pkg/hunting.py`, `dod_bot_pkg/planner.py`): `evaluate_favor_hysteresis()` maps numeric favor onto `FAVOR_RANKS` (`tolerated -> liked`), suppresses favor farming during active `race_trouble`, gates risky boss fights in `BossEngine.check_readiness()`, and routes `TaskPlanner.plan_next_task()` ahead of high-XP hunting to `find_mob_room_destination(..., prefer_easy=True)` for fast kill+sac recovery.
  - **One-Round Burst Margin `HIT_MARGIN = 2.5`** (`dod_bot_pkg/bosses.py`): `compute_mob_danger()` and `check_readiness()` enforce `hp_scale >= 2.5 * max_burst` (`hit_margin_exceeded` / `hp_max_below_hit_margin`).
  - **Alignment Soft/Max Drift Guard (`150/220`) & Post-Flee Step-Away** (`dod_bot_pkg/survival.py`, `dod_bot_pkg/combat.py`, `dod_bot_pkg/hunting.py`): `check_alignment_drift_safety()` blocks risky alignment-pushing and unknown-alignment mobs above `align_soft=150` under tight caps/race-trouble; `step_away_after_flee()` moves one safe non-returning exit away before reciting recall scrolls and aborts if caught in or still in combat.

