# Dawn of Demise — Mechanics and Evidence Notes

## Evidence labels
Use these labels on every mechanic: **LIVE-VERIFIED**, **HELP-DOCUMENTED**, **USER-REPORTED**, **INFERRED**, **CONFLICTING**, or **UNKNOWN**. Preserve source and confidence. Do not promote an inference or user report to a confirmed mechanic.

## Attributes
All seven attributes must be represented in character creation, training, equipment evaluation, and planning:
- **STR:** reported effects include carry weight, damage roll, hitroll, bash/stun/bashdoor/shove/drag success, and dual-wielding heavier weapons.
- **DEX:** reported effects include item capacity, natural armor class, movement gain/regeneration, bash/stun, weapon poisoning, and potion use in combat. Poor DEX may cause valuable vials to be dropped.
- **CON:** reported effects include HP gained per level, HP regeneration, movement gained per level, and mental endurance.
- **INT:** help-documented effects include mana gained per level, mana regeneration while resting/sleeping, skill/spell learning, and language learning. INT also affects scroll access.
- **WIS:** help-documented effects include practice points per level and mana gained (less than INT); also reported effects on language learning, trap removal, and weapon poisoning.
- **CHA:** distinguish prices charged to the player from prices paid when the player sells. Do not assume sale-price benefit without evidence.
- **LUCK:** retain in the model; exact formulas/effects are not established here. Do not invent numeric weights or formulas.

Previously reported prime attributes: STR—Paladin, Ranger, Warrior; WIS—Angel, Augurer, Cleric, Demon, Druid; INT—Mage; DEX—Assassin, Thief, Vampire; CON—Psionicist. Prior review reported disagreements in character-creation profiles for Angel, Demon, Augurer, and Psionicist. Recheck against current help/source evidence.

## Skills and spells
- Bare `slist` describes the current character's skills/spells, including current/max proficiency and MinPos/style details.
- `slist <class>` describes class progression/unlock information.
- `slist <low> <high>` may return a current-character level range.
- Store current-character data and class progression separately; do not overwrite one with the other.
- A real captured output included: `Spell: armor Current: 0 Max: 95 MinPos: fighting (evasive)`. Verify parser support and enforce MinPos/style through the actual brain.
- Do not use an ability merely because it is known; check unlock, practice/proficiency, resource cost, MinPos, and required style.

## Intelligence and scrolls
Previously captured help evidence states: below level 20, anyone can recite scrolls; levels 70–80 require 23 INT; 80–90 require 24 INT; 90–100 require 25 INT. Mental Barrier is a Psionicist ability that temporarily increases INT according to proficiency; capture exact amount/duration before relying on it. Verify exact help wording and boundary conditions against the current corpus.

## Food, water, and survival
User-reported food policy:
1. Use safe carried food when available.
2. Use food in the current room when available.
3. At Hilorex when the Avatar is present, buy inexpensive food using the reported `say I need food` interaction (reported cost: one copper).
4. Away from a food source, use a verified, practiced class food spell only when appropriate and affordable.
5. Otherwise route to a verified shop/source; do not waste travel or mana.
Not every class has `create food`. Food and water spells are class-limited; verify availability before use.

## Consumable safety
Classify every consumable/activated item as verified beneficial, verified harmful, conditional, unknown/partially identified, conflicting, or known fatal. Unknown, conflicting, partially identified, or potentially harmful items must not be autonomously consumed, quaffed, drunk, eaten, recited, or activated. Identified does not automatically mean safe. User reported Blood of the Martyr may be fatal on consumption; this is a user-reported warning, not independently confirmed by the referenced egg corpus. Verify command outcome and inventory/resource changes; prevent repeated attempts after rejection, dropping, or failure.

## Economy
User reports merchants accept only certain categories, often accept only 1–2 of an item before becoming uninterested until reset, and have finite gold. Track acceptance, per-item limits, cash, reset observations, rejected offers, and actual transaction outcomes. Check item usefulness before selling. Reconciled currency conversion across `supplies.py`, `ladder.py`, `parser.py`, and `equipment.py` uses **1 platinum = 500 copper** (`copper=1, silver=10, electrum=50, gold=100, platinum=500`, `OFFLINE_VERIFIED` via `tests/test_master_reconciliation_regressions.py`; live `worth`/`score` check on `tdod.org:4000` still pending). Test CHA effects on merchant buy prices and sale proceeds separately. Theodore Dobbins and high-level farming details are user-reported leads; verify conditions, net proceeds, resource costs, and risks before automation.

## Death and corpse recovery
Help sources reportedly conflict on corpse decay/recovery timing. Retrieve a corpse promptly after a natural death; do not wait based on an unverified timer. Never deliberately die to test this. When an expired or unrecoverable corpse timer occurs (`kzi.txt`), clear `corpse_recovery`, record a failure lesson, back off retries, and generate a persisted `regear_plan`.

## World and starter-area leads
User-reported context: Hilorex/Hobgoblin Keep and Recall 1; Blackmoor and Recall 2; clan/order hall and Recall 3; Magical Room accelerates mana restoration; Avatar of Hilorex provides restoration under conditions; Nestor is a shopkeeper and Knat is a town. **Log-verified (`kzi.txt:283-287`, `egg.txt`)**: bare `recall` displays `Possible recall locations:` (`1 -- Hilorex`, `2 -- Blackmoor Square`) and prints `Recall point set to: <name>` without teleporting; actual emergency recall requires `cast 'word of recall'` or a recall book/scroll (`plain_recall_sets_point_only` KV). **Log-verified (`LL.txt:1688-1825`)**:
- Resting/sprawling (`You sprawl out haphazardly.`) causes movement attempts to return `Nah... You feel too relaxed...` and spells to fail with `You're too relaxed to cast that spell.`; Cleric heals must wake/stand before casting.
- Dying in Hobgoblin Keep (`LL.txt:1774-1798`) with no deity triggers `...Everything begins to fade to black.` and pulls the soul to `#1730 Magical Room`, where `The magical energies of this room are absorbed!` restores HP/Mana (`1/52 -> 21/52hp`, `13/141 -> 67/141m`).
- Ankheg special attack on flee (`LL.txt:1689-1691`): `In an attempt to flee, the ankheg squirts a blast of acid!` accompanied by `You've been hit!` and bleeding ticks (`You wish that your wounds would stop BLEEDING so much!`).
- **HELP TRAIN Disabled Pre-Gate (`egg.txt` / `HELP-DOCUMENTED`, `dod_bot_pkg/skills.py`)**: `SkillsManager.is_stat_training_backed_off()` inspects `parse_help_train().get("disabled")` BEFORE visiting trainers, persisting `stat_training_disabled=True` when `HELP TRAIN` reports `"is no longer functional"` / `"must keep your assigned attributes"`.
- **Permanent Light Protection & Post-Flee Recall Scroll Safety (`cartobot/dodbot.py` `8,544`L fallback, `dod_bot_pkg/survival.py`, `dod_bot_pkg/equipment.py`)**: Permanent/lasting lights (`Eye of Hilorex`, `everburning`, `sunstone`, etc.) cannot be overwritten by burnable torches/candles/lanterns; `attempt_recall_escape()` steps one safe non-returning exit away (`step_away_after_flee()`) before reciting recall scrolls and blocks scroll recites while `in_combat`.
- **Deity Favor Hysteresis, Alignment Drift Bounds & `HIT_MARGIN = 2.5` (`dod_bot_pkg/survival.py`, `dod_bot_pkg/combat.py`, `dod_bot_pkg/bosses.py`)**: Favor hysteresis triggers below `"tolerated"` until `"liked"` (suppressed during `race_trouble`); alignment soft/max bounds (`150/220`) block alignment-drifting and unknown-alignment targets under tight caps; `BossEngine` enforces `hp_max >= 2.5 * expected_burst`.
- **Stomach Thirst/Fullness Cap (`48` / `210s` decay / `280s` meal block) (`cartobot/dodbot.py` `9,139`L `cartobot_tested` -> `OFFLINE_VERIFIED`, `survival.py`, `supplies.py`, `combat.py`)**: Fountain drinking (`"You take a long thirst quenching drink."`) and eating full (`"You are full."`) fill SMAUG stomach capacity (`48`, resetting thirst decay `210.0s/pt` and meal block `280.0s`), blocking additional potions (`"Your stomach cannot contain any more."`, `60s` backoff) while leaving scrolls usable. Potions refused due to stomach fullness must NOT be decremented or permanently rejected, and combat heals falling empty must immediately defer to `flee`. Scroll/potion items (`\b(?:scroll|potion)\b`) are excluded from food keyword learning/matching (`"scroll"` vs `"roll"`).
- **Worn Gear Wear Tags & Numbered Dual-Slot Repair (`cartobot/dodbot.py` `9,139`L `cartobot_tested` -> `OFFLINE_VERIFIED`, `equipment.py`, `ladder.py`, `bosses.py`)**: Equipment output carries `(in need of repair)` through `(in great need of repair)` / `(in dire need of repair)` / `(badly worn)` / `(worthless)` / `(almost broken)` / `(in scraps)` ahead of `(Magical)`. Severe wear (`repair_severe`) gates boss fights; blacksmith repair requires removing worn items (all copies on dual slots), repairing `<kw>` / `2.<kw>`, and re-wearing.
- **Warmup `cramps` (`Missvict`) & Movement/XP Mechanics (`cartobot/dodbot.py` `9,139`L + SMAUG `fight.c`, `skills.py`, `combat.py`, `hunting.py`, `db.py`)**: `warmup` shares `"cramps"` between active-buff failure (`3600s` backoff when `skills:warmup_active` and not cooled down) and ~5% fail (`60s` retry). `"not ready to go"` classifies as non-permanent `level_restriction` without treating ambient `"Better leave the room before the fighting starts."` as a blocked exit. SMAUG `fight.c xp_compute` tapers per-round XP via `max(0, min(13, mob_level - player_level + 10)) / 13.0` (verified in `compute_round_xp_taper()`).

## Quests, public broadcasts, and shop purchases
- **Local-Only Runtime & Fail-Closed Knowledge Startup (`OFFLINE_VERIFIED`, `dod_bot_pkg/config.py`, `brain.py`, `db.py`)**: `cartobot_sync_enabled` defaults to `False`, runtime `assimilate_repository_knowledge()` emits a deprecation warning, player-knowledge seeding is skipped when DB counts are populated, and `verify_local_runtime_db(fail_if_unpopulated=True)` / `--require-populated-db` fail closed on missing, schema-broken, or unpopulated `dod_master.db` files.
- **Public Quest Broadcast Detection (`UNKNOWN` exact live server format / `INFERRED` patterns -> `OFFLINE_VERIFIED` handling, `dod_bot_pkg/parser.py`, `brain.py`, `quests.py`, `db.py`)**: `StreamParser` extracts public quest broadcasts (`[Quest] ...` and untagged `"Congratulations to <player> on completing the quest..."`) while stripping ANSI and rejecting chat/tell/say chatter (`_QUEST_ANN_CHAT_GUARD_RE`). `BotBrain.on_incoming_line` routes quest broadcasts even during combat or `_PendingCapture` captures, records rows in `quest_announcements`, matches strictly against current character name + explicit title (or single active quest if untitled), and idempotently reconciles XP/glory/QP/gold without double-counting. Exact live `tdod.org:4000` broadcast string format remains **UNKNOWN** (`public_quest_announcement_unverified_format`).
- **Turn-In Stage Verification Guard (`OFFLINE_VERIFIED`, `dod_bot_pkg/quests.py`)**: Bare `"thank you"`, `"you give "`, `"reward"`, `"congratulations"`, `"very well"`, and `"good job"` (`NPC_ACK_ONLY_RE`) never mark a quest completed. Instead `quest_stage` advances (`item_given` / `npc_acknowledged` / `command_sent`) with `awaiting_completion_verification=True`, blocking repeated `give` commands or fall-through back to combat/`get` steps until authoritative completion text or public quest broadcast is observed.
- **Unified Shop Purchase Confirmation (`OFFLINE_VERIFIED`, `dod_bot_pkg/equipment.py`, `supplies.py`, `survival.py`, `ladder.py`)**: All shop purchase paths require `SHOP_BUY_CONFIRM_RE` and `not SHOP_BUY_REFUSE_RE` before debiting currency or crediting items/consumables/light.

Every mechanic must retain source, exact location, confidence, contradictions, affected code path, and test status. This file is an index, not an authority overriding original evidence.
