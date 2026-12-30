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

Every mechanic must retain source, exact location, confidence, contradictions, affected code path, and test status. This file is an index, not an authority overriding original evidence.

## Additional user-reported corrections and leads — not independently verified

These are preserved as explicit user-reported evidence, not promoted to help-documented or live-verified mechanics. Each item requires source/log corroboration and a runtime consumer before it can count as functionally integrated.

- **Word of Recall position:** User reports that Word of Recall can be cast while resting; sleeping prevents casting. Preserve this distinction and verify against the exact spell MinPos and server response.
- **Create Spring position:** User reports Create Spring cannot be cast while fighting unless the actual class SLIST MinPos/style explicitly permits that position. Never infer permission from spell name or generic rules.
- **Command semantics:** identify is for items; consider is for mobs. Do not substitute one for the other.
- **Bark Skin:** User describes Bark Skin as a damage-reducing buff usable on self or another player; verify target syntax, class access, duration and effect.
- **Trap crafting and placement:** User reports traps require recipe components, are assembled/set/placed, and can trigger when mobs enter the trapped room, starting combat. Verify component recipes, command syntax, trigger conditions and consumption.
- **Object traps:** trapobject is reported as situational for mobs that pick up items, not a universal substitute for room traps.
- **Assassin priority:** User reports assassin play is currently more PvP-oriented and should be lower priority for autonomous PvE progression while player encounters remain rare. This is a prioritization lead, not a class capability exclusion.
- **Arrow spells:** User reports some arrow spells may be usable during combat when the exact SLIST MinPos/style permits it. Check the actual class entry before applying a blanket prohibition.
- **Unresolved spell rendering:** piyart may be a class-language or rendered spell name; identity remains unknown until matched to authoritative SLIST/help evidence.
- **Spell success cap:** User corrected the maximum spell success assumption to 20%. Do not retain the earlier 20–25% estimate as a confirmed range; resolve the underlying source and update dependent calculations.
- **Currency storage:** User reports gold cannot be stored in bags. Keep carried currency separate from container inventory and verify with a non-destructive live observation.
- **Theodore Dobbins:** User reports Theodore is a wandering Knat shopkeeper. Location, route, shop stock, level and combat behavior remain unverified leads; do not hardcode a single room.
- **Hilorex food source:** User reports Avatar of Hilorex food costs one copper. Verify the interaction, price and stock before autonomous purchase.
- **Create Food availability:** User reports Create Food is class-limited (estimated about three classes). Do not assume all classes can cast it; query complete class SLIST.
- **Magical Room:** User reports the Magical Room accelerates mana regeneration. Quantify only from a correlated before/after state trace.
- **Scarlet Knights shop:** User reports Respite restores +3 mana, Embrace heals, and Mind restores +3 psi. Verify exact items, prices, stock, target restrictions and transaction outcomes.
- **Psionicist scroll access:** User reports a level-12 Psionicist with INT 13 can use psi scrolls. Keep as a testable boundary example, not a universal threshold.
- **Knat/Nat spelling:** Preserve both observed spellings as an unresolved entity-name alias until a source or live room identifies the canonical spelling.

### Required treatment

Every item above remains USER-REPORTED unless independently corroborated. A user correction can supersede an earlier model assumption, but it does not by itself establish a server mechanic. Retain the exact claim, provenance, affected runtime decision and verification state; where the claim conflicts with help, SLIST or live output, record the conflict rather than silently choosing one.
