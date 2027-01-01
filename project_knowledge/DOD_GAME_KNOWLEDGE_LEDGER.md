# Dawn of Demise — Working Game Knowledge Ledger
**Status:** Living reference; mandatory pre-read for every Squishums gameplay audit, code review, test design, and mechanics-related implementation.
**Game:** Dawn of Demise (DoD), MUD server `tdod.org:4000`
**Maintainer:** ChatGPT (ledger coordinator); all agents contribute evidence with provenance. Project director (user) resolves scope and policy decisions.
**Last refreshed:** 2027-01-01
**Authority rule:** This ledger is an index and normalized interpretation, not a substitute for original help text, SLIST output, runtime transcripts, source code, or direct server evidence. Always reopen the cited source passage before making a consequential claim.

## 1. Mandatory use on every audit
At the beginning of every audit/review session:
1. Read this ledger, `GAME_MECHANICS.md`, `KNOWLEDGE_INTEGRATION_LEDGER.md`, `GAMEPLAY_LOG_FINDINGS.md`, and relevant `UNRESOLVED_QUESTIONS.md` entries.
2. Identify the exact mechanic domains touched by the code under review. Search the source register and evidence IDs; read original help/SLIST/log passages, not just this summary.
3. Read the current implementation and tests, then trace evidence → parsing/ingestion → normalized representation → database → retrieval → character/world context → planner → CommandGate → server command → response parsing → state delta/outcome.
4. Check whether the bot could obtain the needed fact directly from the game at decision time. A nullable/stale bot field is not proof that the game information is unavailable. Prefer a safe, read-only query when the game provides one.
5. Record new facts, corrections, contradictions, confidence changes, source coverage and code implications in this ledger in the same work session.
6. Keep source knowledge, user-confirmed rules, historical runtime observations, offline tests, and hypotheses separate. Never silently promote one evidence class into another.
7. Include relevant ledger IDs in audit findings and regression tests. If the ledger is wrong or incomplete, fix it before using it to justify code behavior.

## 2. Evidence and confidence vocabulary
Evidence class:
- **HELP-DOCUMENTED** — verbatim game help output, with exact topic/source location.
- **SLIST-DOCUMENTED** — verbatim class/current-character SLIST output; preserve character/class/level and capture date.
- **LIVE-VERIFIED** — direct server observation with command, response, context and state delta.
- **USER-CONFIRMED** — explicit mechanic correction or rule supplied by the project director; authoritative for project interpretation unless contradicted by direct source evidence, in which case flag conflict and ask.
- **USER-REPORTED** — user-supplied observation/lead not yet independently corroborated.
- **OFFLINE-VERIFIED** — reproducible test against implementation; proves code behavior, not live game truth.
- **INFERRED** — reasoned interpretation; never treat as game fact.
- **CONFLICTING** — sources disagree; preserve both.
- **UNKNOWN** — insufficient evidence.

Implementation status (track separately): `UNTRACED`, `PARSER_ONLY`, `STORED_ONLY`, `RETRIEVABLE`, `DECISION_INTEGRATED`, `GATE_ENFORCED`, `OUTCOME_VERIFIED`, `OFFLINE_VERIFIED`, `LIVE_VERIFIED`, `UNSAFE_TO_AUTOMATE`, `BLOCKED`.

Confidence: High / Medium / Low. Confidence describes the evidence for the mechanic, not whether Squishums implements it.

## 3. Source register and coverage
| Source ID | Source artifact | Known scope / coverage | Use and limitations |
|---|---|---|---|
| SRC-HELP-EGG-822 | Library capture `egg (1).txt`; repository has related `egg.txt` | 17,082 lines; sequential requests 1/822–822/822; explicit completion marker at line 17081 | Full help-request sweep. Completed sequence does not mean 822 unique successful bodies. |
| SRC-HELP-GPTR | `GPTR.txt` | 242 lines; includes HELP SKILLS, HELP SLIST, HELP PRACTICE | Focused help reference; see exact practice rules below. |
| SRC-HELP-GPTR2 | `GPTR2.txt` | 415 lines; includes a detailed Cleric SLIST through Level 100 and practice balance capture | Historical character-specific output, not a universal class profile or current live state. |
| SRC-SLIST-20261220 | `2026-12-20#23-05-18.txt` | 1,672 lines; manifest records 13 classes / 1,394 skill rows | Separate SLIST capture, not part of the 822 help-topic count. Historical. |
| SRC-LOG-KZI | `kzi.txt` | 673 lines | Historical gameplay/runtime trace; supports recall, corpse, parser and recovery analysis. |
| SRC-LOG-LL | `LL.txt` | About 2,500 lines; key spans 680–725 and 1651–1825 | Historical gameplay trace for rest/healing, death chain, room identity and ankheg behavior. |
| SRC-LOG-DEC05 | `2026-12-05#19-35-30.txt` | Long captured gameplay transcript; practice outputs located at lines 751 and 1700 in the reviewed copy | Shows server response balances including 0 and 3 sessions. Historical. |
| SRC-CARTOBOT-3 | `cartobot-src (3).zip`, source branch `dolphinesquidhunter-star-Knowledge`, commit `a4fbc227ed88bfe68f9054c18f55e07f0b36a260` | Authoritative Cartobot (3) reference archive; SHA-256 `23fa681d32e48bf683243a11c573c7abf35ce71676510c53c0703381f0c93fee` | Reference implementation; do not execute its live telnet/owner command path. Use for behavior comparison, not authority over DoD help. |
| SRC-DB-MANIFEST | `squishums-repository-ingestion-ci.json` | 822 HLIST entries; 817 distinct/dispositioned; 5 duplicate entries; 814 captured bodies, 1 immortal-only, 1 pending, 1 refused; 2 unresolved; 2,426 unparsed segments retained | Ingestion accounting, not proof every mechanic was understood or integrated. |
| SRC-USER-CORRECTIONS | Project director's explicit mechanic corrections in conversation and prior project records | Rules listed in §4–§8 | Preserve as USER-CONFIRMED; do not relabel as help-documented without corroboration. |

**Coverage discipline:** For every source, track total lines/records, processed ranges, parsed/captured/duplicate/refused/unresolved counts, and hashes where available. The 822/822 request sequence is not the same as 822 unique help bodies. The 13-class/1,394-row SLIST capture is a separate artifact. Historical captures do not establish current live state.

## 4. Command semantics and information acquisition
| ID | Mechanic | Evidence | Confidence | Code/audit implications |
|---|---|---|---|---|
| CMD-001 | Bare `practice` is a read-only query of current skills/spells and remaining practice sessions; it can be checked anywhere. | HELP-DOCUMENTED: `GPTR.txt` lines 160–181; `egg (1).txt` request 580/822, lines 12961–12982. Runtime transcript contains exact remaining-session lines. | High | Must query on startup, reconnect, after level-up and before spending. Missing bot cache is a sync failure, not an unknowable game value. |
| CMD-002 | `practice <skill/spell>` spends a session and requires being at a guild master. | HELP-DOCUMENTED: `GPTR.txt` lines 160–181; `egg (1).txt` lines 12961–12982. | High | Keep read-only query separate from spending; don't travel to guild master to inspect balance. |
| CMD-003 | `practice show <all/spells/skills/weapons/tongues>` filters the practice listing. | HELP-DOCUMENTED: `GPTR.txt` lines 160–181. | High | Useful for targeted ability refresh; parse category outputs without confusing them with spend responses. |
| CMD-004 | `slist` describes current-character skill/spell knowledge; class SLIST describes class unlock/progression; level-range output may be queried separately. | HELP-DOCUMENTED: `GPTR.txt` lines 129–149 and historical SLIST captures. | High for documented output form; exact variants preserve source context | Store current character practice/proficiency separately from class unlock table. Do not overwrite one with the other. |

## 5. Character, skills and spells
| ID | Mechanic | Evidence | Confidence | Code/audit implications |
|---|---|---|---|---|
| SKL-001 | Ability use requires more than knowing its name: check class unlock, current proficiency, resources, target, MinPos and required fighting style. | SLIST-DOCUMENTED: real captured output e.g. `Spell: armor Current: 0 Max: 95 MinPos: fighting (evasive)`; HELP-DOCUMENTED `HELP SLIST`. | High | The ability planner and combat execution must consume the character's actual SLIST fields. |
| SKL-002 | SLIST MinPos/style is decisive for legal position; do not infer that a spell works while fighting from its name or broad category. | USER-CONFIRMED; SLIST-DOCUMENTED for individual abilities. | High | Enforce per-ability MinPos/style in all casts, including precombat and midcombat paths. |
| SKL-003 | Word of Recall succeeds at the resting threshold; asleep cannot cast. | USER-CONFIRMED. | High as project rule | Do not apply generic standing-only cast gate; respect exact spell MinPos and asleep restriction. |
| SKL-004 | Create Spring cannot be cast while fighting unless its SLIST entry explicitly allows a fighting position/style. | USER-CONFIRMED. | High | No generic exception; enforce source SLIST. |
| SKL-005 | Arrow spells may work during combat if the relevant SLIST MinPos permits it. | USER-CONFIRMED, ability-specific SLIST needed. | Medium pending per-class capture | Do not blanket-block all arrow spells or blanket-allow them. |
| SKL-006 | Bark Skin is a defensive damage-reduction buff usable on self or another player. | USER-CONFIRMED. | High as project rule | Model target semantics and damage-reduction effect; check class, proficiency, position, resources and duration. |
| SKL-007 | `identify` is for items; `consider` is for mobs. | USER-CONFIRMED. | High | Keep command selection and parser interpretation separate. |
| SKL-008 | Class tongues / rendered ability names may vary; `piyart` may be a class-language rendering of a spell. | USER-REPORTED. | Low/Medium | Preserve raw names and aliases; verify before mapping or casting. |
| SKL-009 | INT affects mana growth/regeneration, learning and scroll access; WIS affects practice sessions per level. | HELP-DOCUMENTED in current project mechanics notes; exact formulas/boundaries must be checked against original help before optimization. | Medium/High | Don't invent weights; model per-level resource gains and practice budget from observed values. |
| SKL-010 | Mental Barrier increases INT temporarily; exact amount/duration must be verified. | HELP-DOCUMENTED lead in project notes; unresolved exact values. | Medium for effect, Low for formula | Do not depend on it for scroll thresholds until exact values and timing verified. |
| SKL-011 | Historical scroll access thresholds: below level 20 anyone can recite; 70–80 requires 23 INT; 80–90 requires 24 INT; 90–100 requires 25 INT. | HELP-DOCUMENTED lead in `GAME_MECHANICS.md`; boundary conditions need original help review. | Medium | Verify boundaries and interactions before building progression assumptions. |

## 6. Position, combat, target and room safety
| ID | Mechanic | Evidence | Confidence | Code/audit implications |
|---|---|---|---|---|
| POS-001 | Resting/sprawling blocks movement and casting with explicit refusal messages; a Cleric must wake/stand before casting heals. | LIVE-VERIFIED historical trace: `LL.txt` lines 680–725 and 1651–1825; HELP/runtime evidence. | High | Parse position state; healing recovery must stand/wake, re-read vitals, then cast. Never repeat a cast while too relaxed. |
| POS-002 | Bare `recall` displays/sets a recall point; it does not teleport. Actual escape requires `cast 'word of recall'` or a recall book/scroll. | LIVE-VERIFIED historical trace: `kzi.txt` lines 283–287; help capture. | High | Never count bare recall as escape. Verify teleport/state transition. |
| COM-001 | Ankheg may spray acid during attempted flee and cause bleeding damage. | LIVE-VERIFIED historical trace: `LL.txt` lines 1688–1825. | High | Flee is not automatically safe; parse special attacks/bleeding and account for post-flee hazard. |
| COM-002 | Combat target safety must be based on fresh room/target identity, hostile classification and authoritative current state, not stale room mob history. | INFERRED engineering requirement from observed bugs and MUD semantics; AUD-002/003/005/006. | High as safety rule | Fail closed for missing room identity; separate historical spawn from current occupancy; target-specific consider/death/XP attribution. |
| COM-003 | A shopkeeper handing an item to the character indicates a successful purchase or quest-related item transfer; distinguish command context. | USER-CONFIRMED. | High | Do not reject transfer text as irrelevant; correlate preceding buy/give/quest context, item and transaction delta. |
| COM-004 | Variety-cycle/direct multi-target kill must not bypass ordinary acquisition, fresh presence, room safety and target-specific outcome checks. | INFERRED engineering requirement; AUD-006. | High as safety rule | Process one target at a time via common verified workflow. |

## 7. Survival, food, water and recovery
| ID | Mechanic | Evidence | Confidence | Code/audit implications |
|---|---|---|---|---|
| SUR-001 | Word of Recall follows the spell's legal MinPos; sleeping is not a valid casting position. | USER-CONFIRMED + SLIST rule. | High | Use exact position semantics. |
| SUR-002 | Avatar of Hilorex reportedly provides food for 1 copper under the right interaction; user described `say I need food`. | USER-REPORTED / existing `GAME_MECHANICS.md`. | Medium | Verify Avatar present and actual transaction; compare nearby food/shop before creating food. |
| SUR-003 | Create Food is class-limited (user estimates roughly three classes); only use if the current class SLIST/help permits it. | USER-REPORTED. | Medium/Low for class count | Query current character SLIST; do not assume universal availability. |
| SUR-004 | Magical Room restores HP/mana under certain conditions. | USER-REPORTED and historical log evidence; exact conditions/amounts are context-dependent. | Medium | Treat as a recovery location only when current state confirms effect; don't generalize fixed regeneration. |
| SUR-005 | After resting/sprawling, stand/wake before movement or casting. | LIVE-VERIFIED `LL.txt`. | High | Position-aware recovery; prevent repeated failed casts. |
| SUR-006 | Unknown, conflicting, partially identified or potentially harmful consumables must not be autonomously used. | USER-CONFIRMED project safety rule / `GAME_MECHANICS.md`. | High as safety policy | Require verified identity and effect; known harmful/fatal item blacklist. |
| SUR-007 | Blood of the Martyr may be fatal if consumed. | USER-REPORTED warning. | Medium | Treat as unsafe until independently verified; never test by consuming. |
| SUR-008 | Gold cannot be stored in bags. | USER-CONFIRMED. | High | Inventory/economy planner must not count bags as bank storage for gold. |
| SUR-009 | Corpse recovery timing is conflicted; retrieve promptly after natural death; never deliberately die to test. | Conflicting help leads in project notes + user/project safety policy. | High confidence in safe policy, low in exact decay formula | Reconcile exact help passages; keep prompt recovery and no destructive experiments. |
| SUR-010 | Stomach fullness limits additional potions while scrolls remain usable; potion refusal due to fullness must not decrement inventory or permanently blacklist. | OFFLINE-VERIFIED via Cartobot-derived mechanics/tests; requires direct live verification. | Medium | Track stomach fullness and retry/backoff; don't generalize all consumables to one capacity. |

## 8. Economy, equipment and progression
| ID | Mechanic | Evidence | Confidence | Code/audit implications |
|---|---|---|---|---|
| ECO-001 | Currency conversion used by current Squishums paths: 1 platinum = 500 copper; silver=10, electrum=50, gold=100. | OFFLINE-VERIFIED tests; live worth/score verification pending. | High offline, not live | Keep one canonical conversion and seek live corroboration before treating as server-proven. |
| ECO-002 | Merchants may have category restrictions, per-item acceptance limits and finite cash. | USER-REPORTED / project notes. | Medium | Record exact accept/reject, item count and cash changes; don't assume every sale succeeds. |
| ECO-003 | CHA effects on purchase price and sale proceeds must be tested separately. | UNKNOWN / project unresolved questions. | Low | Do not assume symmetrical buy/sell effects. |
| EQ-001 | Equipment can layer within the ABOUT category: silver tunic, grey tabard, shroud of darkness, shroud of lust and toad hide can be worn together. Other wear locations, including gloves, may also layer. | USER-CONFIRMED. | High | Do not enforce one item per conventional slot; derive legal wear flags/layering and test complete combinations. |
| EQ-002 | Enchanted equipment can improve HP and attributes; enchant eligibility depends on item flags and character/class/race/alignment restrictions. | USER-CONFIRMED. | High as broad rule; exact recipes/flags need evidence | Model item-level eligibility and all restrictions, not one global enchant predicate. |
| EQ-003 | Example restriction: Demon cannot wear anti-good/anti-vampire gear or gear enchanted for good alignment. | USER-CONFIRMED example. | High for stated example | Preserve alignment/race/class restrictions; don't infer all restrictions from this one example. |
| EQ-004 | Enchanting requires a sufficiently high-level Mage or Druid depending on flags; likely later-game (~50–60+) per user estimate. | USER-REPORTED. | Medium/Low for level estimate | Do not automate enchanting until exact item flags, enchanter class/level and success conditions are sourced. |
| EQ-005 | Gear repair state includes multiple textual wear tags; severe wear should gate high-risk fights. | OFFLINE-VERIFIED via Cartobot-derived source/tests; live confirmation pending. | Medium | Parse all tags and verify repair transaction before claiming restored durability. |
| EQ-006 | Maintain a per-character equipment-condition ledger from combat damage reports (item identity/copy and wear state); update it on each report, reconcile periodically with authoritative inventory/equipment inspection, and batch repairs when accumulated condition loss makes the trip/cost worthwhile. Repair urgency must account for item importance, severity, number of damaged pieces, current funds, nearby blacksmith access and combat risk. A user-reported blacksmith exploit in the Level 50s may change repair economics; its exact unlock, mechanics, legality and cost effect are not yet verified. | USER-REPORTED design requirement; repair wear tags/dual-copy mechanics separately OFFLINE-VERIFIED in legacy Cartobot-derived tests; exploit USER-REPORTED only. | High for required behavior; low/unknown for exploit details and exact thresholds | Preserve each damage event and item-copy identity; do not lose condition between fights/restarts. Avoid expensive one-item repair trips for minor wear when safe to defer; repair before severe wear threatens important gear or a high-risk encounter. Verify repair command result and post-repair condition; never claim repaired from command dispatch alone. Determine exact repair cost curve and Level 50s exploit from authoritative DoD source before automating the optimization. |
| PROG-001 | WIS affects practice sessions awarded on level gain; exact amount depends on game rules. | HELP-DOCUMENTED lead; runtime practice balances observed. | Medium | Derive actual session awards from score/practice output; do not invent a formula. |
| PROG-002 | Progression and XP are target-/round-dependent; Cartobot source contains SMAUG XP taper formula, but server equivalence requires evidence. | Cartobot source / OFFLINE-VERIFIED helper; live DoD verification pending. | Medium/Low | Use observed XP per target and server score; do not project Level 100 time from generic XP assumptions. |
| PROG-003 | Ultimate objective: Level 1→100, remort, second class to 100; remort requirements and transitions not yet live-verified. | Project requirement; exact game rules UNKNOWN. | High for objective, unknown for mechanics | Keep remort and second-class gates blocked pending authoritative source and live evidence. |

## 9. Shop and interaction semantics
| ID | Mechanic | Evidence | Confidence | Code/audit implications |
|---|---|---|---|---|
| SHOP-001 | Purchase confirmation must be grounded in server transaction text and item/currency delta. | OFFLINE-VERIFIED common purchase regexes; user-confirmed transfer interpretation. | High as acceptance rule | Do not debit/credit on generic acknowledgement alone. |
| SHOP-002 | Shopkeeper “hands you” an item can be a successful buy or quest transfer. | USER-CONFIRMED. | High | Correlate command context and inventory/currency change; don't classify phrase as unrelated by default. |
| SHOP-003 | Theodore Dobbins is a wandering Knat shopkeeper. | USER-REPORTED. | Medium | Treat as mobile NPC lead; discover current room rather than fixed map pin. |
| SHOP-004 | Knat/Nat shop source may carry trap recipe items (user spelling uncertain). | USER-REPORTED. | Low/Medium | Verify exact merchant/name and stock before encoding. |

## 10. Traps
| ID | Mechanic | Evidence | Confidence | Code/audit implications |
|---|---|---|---|---|
| TRAP-001 | Traps require recipe components; set/place the trap, then a mob may trigger it and combat begins. | USER-REPORTED. | Medium | Model recipe, set/place, trigger and combat transition separately; verify each step. |
| TRAP-002 | `trapobject` creates/uses an object trap and is situational for item-picking mobs. | USER-REPORTED. | Medium/Low | Do not treat as a general mob combat ability; verify target behavior. |
| TRAP-003 | Assassin trap mechanics may be PvP-oriented and lower priority because few players are present. | USER-REPORTED. | Low/Medium | Keep out of early PvE progression until verified PvE utility exists. |

## 11. Current code-audit links and mechanics implications
- **AUD-001 / INT-06 — healing reserve:** mandatory healing readiness must not fall through to optional hunting/training when restock cannot be planned.
- **AUD-002 / AUD-003 — room identity/safety:** missing or stale room identity must fail closed; all target acquisition paths share one room-safety validator.
- **AUD-004 — crowd safety:** classify hostile mobs separately from shopkeepers, guards, players, corpses and neutral NPCs; unknown HP policy needs explicit director decision.
- **AUD-005 / AUD-012 — occupancy freshness:** historical room mob list is not current occupancy; store observation timestamp/provenance and TTL.
- **AUD-006 — variety cycle:** no direct kill command bypass; one target per room via common safety/acquisition path and target-specific XP/death attribution.
- **AUD-007 — consider identity:** generic/partial token matching is not adequate proof that a consider response describes the intended target.
- **AUD-008 — room-level eligibility:** area averages/catalog ratings must not hide safe individual rooms/targets absent verified area-wide restrictions.
- **AUD-009 — practice synchronization:** see CMD-001–004; the game provides an anywhere read-only query. Bot `None` means failed/incomplete synchronization and must block spending, never authorize it.
- **AUD-010 — unknown max HP:** unresolved safety policy; distinguish missing telemetry from full health and seek refreshed score before continuing combat.
- **AUD-011 — buffs:** ordinary precombat buffs must be checked against class, ability MinPos, target, resources and active affects; Bark Skin is a confirmed defensive buff.
- **PR #68 — Cartobot (3):** use only the verified Cartobot (3) archive as reference; source migration PR remains separate from game-mechanics authority.

## 12. Open questions — evidence-first
1. Exact class/race prime attributes and conflicting character-creation profile values.
2. Complete per-class SLIST unlocks, current/max proficiency, MinPos/style, targets, costs, prerequisites and level boundaries; ensure all 13 classes/1,394 rows are parsed and source hash is pinned.
3. Exact Mental Barrier INT increase/duration and scroll threshold boundary conditions.
4. Exact food/water spell availability by class and Avatar of Hilorex interaction/availability conditions.
5. Corpse decay/recovery contradictions in help sources.
6. Merchant accept categories, per-item cap, cash reset, CHA buy vs sell effects.
7. Trap recipes, merchant source, trap placement/trigger mechanics and PvE value.
8. Enchantment restrictions and exact enchanter class/level/item-flag rules.
9. Exact remort and second-class rules, retained skills/gear/attributes and level transition.
10. Exact server public quest broadcast format.
11. Live verification of currency conversion, XP award behavior, stomach cap and other Cartobot-derived mechanics.
12. Exact separate MUD connection repository identity and its interfaces/ownership; do not guess.

Before asking the user any of these, search all available source artifacts, code, logs, Cartobot (3), database and prior corrections. Ask only when evidence cannot resolve the question.

## 13. Refresh log
| Date | Refreshed by | Sources reviewed | Changes | Limitations |
|---|---|---|---|---|
| 2027-01-01 | ChatGPT | Complete 822-request help sweep; GPTR; GPTR2; Dec 5 runtime transcript practice lines; GAME_MECHANICS; KNOWLEDGE_INTEGRATION_LEDGER; GAMEPLAY_LOG_FINDINGS; unresolved questions; prior user-confirmed mechanics | Created stable mechanic IDs; recorded bare practice query semantics; separated evidence classes; linked code audit findings and open questions | Historical captures only; not every original help body re-opened in this single ledger-authoring pass; live server not connected. |

## 14. Session refresh checklist
- [ ] Read this ledger and domain notes.
- [ ] Pin repo branch and exact commit; record file blob SHAs.
- [ ] Identify mechanic IDs relevant to the audit.
- [ ] Read original help/SLIST/log evidence for each relevant ID.
- [ ] Check the game-side read-only query before treating any bot value as unknowable.
- [ ] Trace parser → DB → retrieval → planner → gate → command → response → state.
- [ ] Inspect tests for missing negative/adversarial cases and false-positive success.
- [ ] Compare Cartobot (3) only where useful; never treat its code as authoritative game rules.
- [ ] Update this ledger with new facts, source locations, code implications and status.
- [ ] Update `KNOWLEDGE_INTEGRATION_LEDGER.md` for evidence-to-code-to-execution changes.
- [ ] Report what was refreshed, what was not, and any remaining blockers.


## 15. External client research — Dragon's Exodus (DE)

**Research ID:** EXT-DE-CLIENT-001  
**Review date:** 2027-01-01  
**Status:** DOCUMENTATION AUDIT COMPLETE; BINARY/SOURCE AUDIT NOT YET COMPLETE  
**Target:** Official Dragon's Exodus web/desktop client; game endpoint advertised as `dragons-exodus.net:1234` (TLS 1236).  
**Primary sources:**  
- Official client guide: https://www.dragons-exodus.com/client-guide.html  
- Official downloads/release page: https://www.dragons-exodus.com/downloads.html  
- Official Play page: https://www.dragons-exodus.com/playde.html  
- Official changelog: https://dragons-exodus.net/changelog.html  

### 15.1 Source availability and licensing

- The official site distributes a standalone desktop client for macOS, Windows and Linux and a browser client. The downloads page advertises platform installers and SHA-256 checksums.
- The official documentation reviewed does **not** identify a public source repository or state an open-source license. A GitHub web search for the exact client/project name did not locate an attributable source repository. This is **not proof that source is unavailable**; source publication may be elsewhere or unindexed.
- Binary acquisition was attempted for the advertised Linux AppImage, but the download host was inaccessible from the current research environment. No binary was obtained, executed, unpacked or reverse-engineered. Do not call this a source-code audit.
- Current official search-index result advertised client version 2.5.2 dated 2026-10-30; a separately opened cached downloads page showed 2.4.0 dated 2026-10-17. Treat exact latest version as requiring a fresh direct confirmation; do not pin the cached 2.4.0 page as current.
- **Licensing gate:** do not copy code, assets, scripts or implementation details from a binary absent a verified license and authorization. Public documentation may inform independent designs; implement clean-room equivalents against DoD's own protocol and safety rules.

### 15.2 Documented client architecture and capabilities

| DE feature | Evidence from official documentation | Potential Squishums value | Status / caution |
|---|---|---|---|
| Shared web/desktop widget system | Client guide says all screen elements are widgets; widgets dock, float, resize, collapse; overlay/solid modes | Modular operator dashboard: vitals, target, affects, room, route, command queue, safety state | UI concept; not autonomous decision logic |
| Per-character session profiles | Layout/settings remembered per character | Character-specific layouts and preferences | UI-only feature |
| Full desktop session history | Desktop stores full logs on disk; searchable with Ctrl+F; web keeps only recent session data | Durable transcript archive, searchable event timeline and replay/debug evidence | Squishums already has raw logs; improve indexing/search/retention, not duplicate storage blindly |
| Sandboxed Lua scripting | Built-in Lua triggers, aliases, timers, GMCP callbacks, line gagging, custom widgets; scripts have no network access | Event-driven extension surface for safe, local UI/telemetry integrations | Do not add an unrestricted scripting surface to the autonomous brain; preserve CommandGate and capability limits |
| GMCP event access | Scripts subscribe to named GMCP packages; reference tab shows package list and live data | Prefer structured telemetry to fragile prose parsing when DoD exposes equivalent GMCP | DoD is SMAUG; DE's GMCP schema is game-specific and cannot be assumed available on DoD |
| Structured vitals and target events | Example subscribes to Char.Vitals and Char.Target; exposes hp/maxhp/mana/maxmana and target id/hp/name | Structured HP/mana/max values and target identity; event-driven state refresh; avoid defaulting unknown values to full health | Verify DoD server's actual negotiated protocol and fields first |
| Local item database API | `de.items.find()` searches client-loaded item data; returns nil while loading, empty list for no matches | Fast item catalogue lookup and clear loading/unknown/no-match states | Squishums has its own item catalogue; assess source completeness and data provenance |
| Local area atlas API | `de.atlas.area(name)`; returns area, room count, explored/total; async `de.on_atlas` callback | Area map retrieval, exploration coverage, and event-based map-ready handling | DE atlas is its own game's data; only architecture is transferable |
| Full world map | Downloads page 2.5 release notes describe one world map, room selection/details, area-map sidebar, floors, area/room search, hover room notes | Map overview + area detail pane, floor-aware graph, search and persistent annotations | DoD mapping needs its own vnum/room identity and verified exits |
| Character exploration persistence | Changelog says web client began using character's map data rather than storing its own | Keep authoritative exploration in shared bot DB/server data, with multiple views as projections | Strong architecture candidate; confirm DoD map ownership semantics |
| Room travel shortcut | 2.5 release notes say compact room cards provide Travel and Area Map shortcut | Click-to-plan route / travel preview from room cards | Must not execute direct map travel; any movement still goes through planner and CommandGate |
| Map notes | 2.5 release notes say personal room notes visible on hover | Room annotations: trainer/shop/quest giver, hazards, route caveats, known spawn, evidence date | Add provenance and TTL; never treat a note as current occupancy |
| Command queue and cooldown widgets | Changelog says dedicated panel for queued commands and cooldowns | Visible command queue, cooldowns, in-flight action, blocked reason | Must mirror CommandGate state; UI must never bypass it |
| Effects/debuff widget | Client guide describes text/icon effects display; changelog includes buffs/debuffs and maintenance | Persistent buff/debuff ledger, expiry estimates, maintenance priorities | Use DoD affects output and SLIST rules; DE spell semantics are not transferable |
| Custom buttons | Lua-created buttons can send commands; sample includes heal/flee/camp | Optional human operator controls and diagnostics | Any button capable of sending DoD commands must route through CommandGate; never expose raw send |
| Searchable history | Full session transcript search | Faster defect investigation and audit correlation | Ensure raw output preserved and timestamps/character/session attached |

### 15.3 Mapping comparison: DE vs Squishums

**DE documented approach**
- Client exposes a first-class atlas API and loads area atlas data for scripts.
- Area objects expose mapped room count and explored/total counts.
- Version 2.5 release notes describe a world map with room selection, details sidebar, area maps, floor navigation, search and personal room notes.
- Changelog says character map data is used by the web client rather than the client keeping its own independent map.
- Room cards expose Travel and Area Map shortcuts.

**Squishums current inspected implementation**
- `dod_bot_pkg/mapper.py`: vnum/room identity; room and exit observations; verified/unblocked-exit Dijkstra; resumable DFS/flood-fill; safe exploration; door/key handling; confirmed hidden-content probes; desync stop/look/replan.
- `dod_bot_pkg/mudlet_map.py`: display-only Mudlet map projection; game vnum as room ID; resolves areas from DB; does not overwrite/delete pre-existing user rooms; tags bot-created rooms; flags title conflicts; colours dangerous/secret rooms; marks unexplored exits; batches map operations.
- `mudlet/dod_bot_bridge.lua`: Mudlet transport/UI bridge; includes room coordinate state and map integration.
- **Key difference:** Squishums has an autonomous graph exploration and pathfinding layer plus a separate display projection. DE's public docs describe a polished client atlas and user-facing map but do not establish that the client itself performs autonomous graph exploration or safe route planning. Do not compare DE's map UI as if it were a bot mapper.

**High-value clean-room candidates for Squishums**
1. Map overview + area detail pane + room detail sidebar; room/area search and floor navigation where DoD map data supports it.
2. Persistent room notes with evidence provenance, author, observed-at timestamp and expiry; notes never substitute for live room look/occupancy.
3. Explicit explored/total coverage per area, with separate counters for known rooms, visited rooms, verified exits and unresolved exits.
4. Event-driven map refresh and map-ready notification; avoid polling when a structured event is available.
5. A unified, searchable session history linked to room vnum, character, command, response, state fingerprint and planner decision.
6. Command queue/cooldown/status widgets fed read-only from CommandGate, including current safety block and kill-switch state.
7. Structured telemetry adapters, if DoD actually negotiates a supported protocol; retain text parser as a separately tested fallback.
8. Character/session profiles for UI preferences only; keep game state and knowledge in the authoritative DB rather than per-widget local state.

### 15.4 Required follow-up audit before implementation

- Obtain the official Linux AppImage/Windows portable package and published SHA-256 from a reachable official download path, or ask the user to provide the installer. Verify checksum before static inspection.
- Identify package/runtime framework, embedded assets, protocol negotiation, GMCP package declarations, map data format, persistence boundaries, scripting API, and any local database/cache.
- Determine whether the client has an official public source repository and explicit license. Ask the publisher/admin if not publicly stated.
- If binary analysis is permitted, inspect statically in an isolated environment first; do not log into the DE server, execute scripts, send game commands or use credentials without explicit approval.
- Compare actual DE room/atlas records against the official map documentation; establish whether the atlas is static world data, character exploration state, or a merged projection.
- Compare Squishums room identity, exit verification, freshness, route planning, exploration coverage, annotation model, map UI and persistence using the same feature matrix.
- No DE code or feature has been copied or integrated. This is a documented capability review and design shortlist only.

### 15.5 Evidence confidence

- **High:** documented client features explicitly described in the official client guide/download page/changelog.
- **Medium:** candidate architecture implications inferred from documented APIs and examples.
- **Unknown:** source availability/license, internal implementation, binary architecture, persistence schema, exact GMCP payload inventory, map data schema, route algorithm, and runtime behavior.
- **Not verified:** any direct DE connection, client execution, protocol capture, map export, source inspection or performance benchmark.



### EQ-006 implementation and audit notes
- Combat damage/wear messages are event updates, not merely transient narration: parse the affected item and copy/slot when available, record the new wear tag/condition, timestamp/source and confidence, and update the working per-character equipment ledger.
- Keep separate fields for last reported condition, last authoritative equipment inspection, accumulated repair burden, and repair status. Periodic checks should be rate-limited and triggered by uncertainty, meaningful accumulated damage, before high-risk content, or before a planned blacksmith visit—not repeated every combat round without cause.
- Repair scheduling should compare expected repair cost and travel/opportunity cost against a configurable condition/severity threshold and the risk/value of the affected equipment. Batch multiple damaged items into one visit when safe. Do not delay repairs past a safety threshold for critical defensive/offensive gear.
- The reported Level 50s blacksmith exploit is not a permission to assume a discount or use an exploit automatically. First establish its exact DoD behavior, requirements, consequences and permitted use from the source corpus and director policy. Until then, model it as an unresolved future economic modifier, not a hardcoded unlock.
- Regression coverage must include multiple damage reports across fights, duplicate item names/copies, item replaced/removed, stale or contradictory condition checks, restart persistence, partial/failed repair, price/currency verification, batching, early-level expensive repairs, and post-unlock economics. No repair is complete until the server response and refreshed item condition confirm it.
