# Hydrogen — Mechanics and Knowledge-Integrity Audit
**Status:** Interim report received; findings are report-derived and require independent verification  
**Mode reported by Hydrogen:** Read-only investigation; no code, database, test, log, branch, or PR modifications; no live MUD session initiated  
**Preserved identifiers:** INT-01..INT-12 and T-01..T-32 remain unchanged. New findings use MECH-01..MECH-21.  
**Primary objective:** Determine whether Squishums has captured and operationally applies the mechanics needed for reliable Level 1–20 progression, while preserving midgame and late-game requirements.

## 1. Executive assessment

Hydrogen's audit identifies a broad gap between stored knowledge and runtime behavior. The database reportedly contains extensive imported help, skills, and Cartobot map data, but critical runtime tables are empty or disconnected, several mechanics are absent from the schema, and code paths use hardcoded assumptions that contradict or bypass the captured rules.

The strongest immediate conclusion is not that Squishums needs another knowledge subsystem. It needs existing knowledge to be made accurate, connected, and actionable in the current planner, combat, navigation, and survival paths.

The most consequential reported early-game blockers are:
- Rest/healing safety fall-through (INT-06/T-02).
- False success accounting (INT-08/T-10/T-11).
- Premature training when practice points or a trainer are unknown (INT-07/T-03).
- Starter-area selection rejected by coarse area-wide readiness (INT-10).
- Unsafe/incomplete map edges (INT-09/T-09).
- Missing DoD-specific consider phrases and kill-cap mechanics (MECH-11, MECH-14).
- Broken Level 1–20 area ranking and polluted quest catalog (MECH-09, MECH-10).
- Skill-list parser corruption and absent MinPos/style data (MECH-03, MECH-12).
- Cartobot map data stored separately from empty runtime world tables (MECH-06).

This report is an interim evidence register, not independent acceptance of every finding. Exact code/database claims still need pinned-commit inspection, reproductions, and tests. The original captured source and exact Cartobot (3) source must be checked before implementation.

## 2. Source inventory and corpus reconciliation

Hydrogen reports inspecting 29 files, with some failed reads and directory listings. Therefore, the inventory below is substantial but should not be described as a complete successful read of every source.

| Source | Reported contents / reconciliation |
|---|---|
| `egg.txt` | 965,667 bytes / 17,082 lines; 822 help requests, 6 duplicate requests, 816 unique topics; 815 archived and one refused; 816 help_topics rows. |
| `GPTR.txt` | 10,184 bytes / 242 lines; hlist capture matching 816 entries. Missing help topics include PALADIN, SEA-ELF, LIZARDMEN, GNOME, REMORT (DoD uses DUALCLASS), WEAR, LAYERING, RACES, CLASSES. |
| `GPTR2.txt` | 20,838 bytes / 415 lines; live session and Format A SLIST entries with Current/Max/MinPos examples. |
| `2026-12-20#23-05-18.txt` | 68,629 bytes / 1,672 lines; 1,395 Format B SLIST entries across 13 classes, plus 158 Format A lines from a misspelled Psionicist query. |
| `kzi.txt` | 36,263 bytes / 672 lines; reported Cleric live-run evidence. |
| `LL.txt` | 211,786 bytes / 2,499 lines; reported Level 5 run, broken area-ladder targets, empty Unknown Area loop, and deaths. |
| `GPT3.txt` | 12,986 bytes / 112 lines; live boot/diagnostic capture. |
| `areas.txt` | 11,859 bytes / 163 lines; area index. |
| `cartobot/dodbot.py`, `cartobot/README.md` | 9,139 and 1,770 lines, respectively, described by Hydrogen as on-disk Cartobot source. |
| `cartobot-src (3).zip` | Hydrogen reports this exact archive was absent from the inspected workspace. This is a workspace-availability claim only; it does not supersede the project director's instruction that Cartobot (3) is the authoritative comparator. Obtain the exact current source from the director/repository before treating the older on-disk source as authoritative. |
| `ISSUE_2_DATABASE_VERIFICATION.json` and `dod_master.db` | Reported baseline manifest and current DB differed in size/table counts; current DB described as 154 tables. |

### Reported corpus defects

- **MECH-01 — refused/missing help body:** BECKLINEON CASTLE was canonicalized from a wrapped hlist label but the server returned “No help on that word.” The refusal text was stored as the help body; manifest status reportedly marks it refused.
- **MECH-02 — boxed help lacks structured mechanics:** 359 boxed spell/skill help topics reportedly contain syntax and short descriptions but omit costs, unlocks, class eligibility, target type, MinPos, and style restrictions.
- Three exact duplicate bodies were reported: TEST/KILL YIGOS, MOVE/MOVEBASICS, and UNRAVEL/UNRAVEL DEFENSE.
- ICQ is reported immortal-only with no body.
- The hlist has no individual entries for several classes/races and no dedicated WEAR/LAYERING/REMORT/RACES/CLASSES topics. DoD's DUALCLASS naming must be respected.

## 3. SLIST coverage and correctness

Hydrogen reports 1,395 source entries versus 1,394 DB skill rows. The one-entry discrepancy is attributed to a Druid tongue-wrap parser bug.

| Class | Source entries | DB rows | Reported issue |
|---|---:|---:|---|
| Mage | 158 | 158 | Two high-level enchant names truncated by server output; MinPos/style absent in DB. |
| Cleric | 144 | 144 | Live Format A confirms position/style restrictions not preserved in DB. |
| Druid | 139 | 138 | MECH-03: wrapped Orcish/Pixie tongue line merged; Pixie lost. |
| Augurer | 130 | 130 | MinPos/style absent in DB. |
| Ranger | 119 | 119 | Dual wield unlock noted; MinPos/style absent. |
| Angel | 110 | 110 | Reported missing from equipment known-class/caster sets. |
| Vampire | 99 | 99 | Blood-point resource; MinPos/style absent. |
| Psionicist | 91 | 91 | Skills/psi rather than spells; typo query produced Format A fallback. |
| Paladin | 89 | 89 | No individual HELP PALADIN topic reported. |
| Demon | 87 | 87 | Blood-point resource; MinPos/style absent. |
| Assassin | 82 | 82 | 15 Trap abilities reportedly ignored by combat rotation. |
| Warrior | 76 | 76 | MinPos/style absent. |
| Thief | 71 | 71 | 7 Trap abilities reportedly ignored by combat rotation. |
| **Total** | **1,395** | **1,394** | **Druid Pixie entry discrepancy; 0/1,394 MinPos and required_style populated.** |

Additional reported issues:
- Costs, target type, combat-only status, MinPos, and required style are not represented in the current skills schema.
- `skills.py` hardcodes 21 skill/spell names not present in the captured DB skill list, including spelling/name variants and generic SMAUG names.
- Four non-DoD classes reportedly remain in class-priority/known-class sets; Angel is reportedly omitted from equipment's known classes.
- Trap abilities for Thief and Assassin reportedly do not enter the combat rotation.

**Acceptance requirement:** parse the full 13-class corpus and verify exact parity, including Druid's 139 entries, then preserve Format A position/style constraints in a structured representation. Do not infer missing mechanics from boxed help.

## 4. Core mechanics and operational gaps

### Movement, mapping, recall
Hydrogen reports that prompt room VNUMs are authoritative room identity; climb exits require climb/fly; some drops are one-way; ferries may require waiting after “In just a second”; recall destinations include Hilorex and Blackmoor Square. It reports that Cartobot room/exit data is populated in cartobot_* tables but local runtime rooms/room_exits are empty. The report also flags one-way recall safety bypasses and missing ferry/fly-link behavior.

### Combat, consider, XP
Hydrogen reports DoD consider uses both experience and strength descriptions. Existing Squishums regex reportedly misses phrases such as “built like a fortress,” “a lot of luck,” “looks very powerful,” and “extremely experienced.” The report also describes SMAUG's rolling killed-mob-kind cap, with the eligible kind count depending on character level, and says Squishums permanently blacklists a mob after a no-XP result rather than rotating kinds.

These are high-impact claims that must be verified against the exact DoD server/source evidence before encoding. A no-XP message must not be treated as proof that a mob is permanently worthless.

### Survival and mental state
Hydrogen reports hunger/thirst and mental state can affect hitroll, sleep, and parser reliability. Hallucination may generate fake rooms/inventory and blindness may render equipment as “something.”. Proposed consequence: prevent hallucinated/blind observations from overwriting trusted map, inventory, or wielded-weapon state. Sleep refusal under fevered mental state should fall back to rest.

### Skills, MinPos, and styles
Hydrogen reports every ability has a live MinPos/fighting-style requirement, but the DB currently stores none. It reports reactive style switching after the server rejects an ability, which wastes turns, and that Berserk prevents fleeing. These restrictions should be checked before command dispatch, not learned through repeated failures.

### Training and practice
Hydrogen reports HELP TRAIN says TRAIN is no longer functional, while HELP PRACTICE permits one guildmaster practice on unlock and further proficiency grows through use. It reports Squishums retries practice repeatedly and can pre-empt hunting when practice points are unknown or no trainer is mapped. This aligns with INT-07/T-03 and should be prioritized for early progression.

### Equipment, repair, layering, enchanting
Hydrogen reports repair remove/rewear handling exists, but class/race/alignment and blind-state checks are incomplete. It flags a false permanent-unwearable interpretation of “won't fit overtop.” The user's established mechanics confirm extensive compatible equipment layering and that later-game enchanting depends on class/level/item flags/alignment. These advanced systems remain documented-only for now; do not implement a new optimizer during the Level 1–20 unblock effort.

### Quests and progression
Hydrogen reports quest_catalog has 70 rows but is heavily polluted by area help pages, an Ilist entry, and duplicate Kill Yigos entries; only eight distinct actual quests reportedly remain. It also reports quests/quest_givers runtime tables are empty. This undermines quest routing but should follow the core kill/XP loop in priority.

### Death, corpse, deity/favor
Hydrogen reports HELP DEATH and HELP CR conflict on corpse decay time; Cartobot uses a conservative 900-second recovery interval. Deity/favor tables are reportedly empty, and supplication/sacrifice workflows are not operationally modeled. Preserve the discrepancy explicitly; use the conservative recovery policy until authoritative live testing resolves it.

### Alignment and racial restrictions
Hydrogen reports alignment shifts push the character away from the victim's alignment and racial min/max alignment can block mental recovery. The alignment_rules table is reportedly empty while several modules query it. This is a serious data-integrity gap, but most of the advanced alignment/favor economy belongs after early survival/combat is reliable.

## 5. Database consistency and disconnected knowledge

Hydrogen reports the database has 154 tables, 46 populated and 108 empty. Key reported gaps:
- **MECH-06:** cartobot_rooms (2,587), cartobot_exits (6,524), cartobot_areas (46), cartobot_mobs (888), and cartobot_items (737) exist, while runtime rooms, room_exits, mobs, shops, shop_items, and related local tables are empty. A reported 9,145 discrepancies include missing rooms/exits and incomplete exits.
- **MECH-07:** knowledge claim identity/conflict logic may flag multiple valid syntaxes for the same command as self-conflicts.
- **MECH-08:** 2,426 unparsed segments reportedly remain unresolved and are consumed only by an analyzer, not planners.
- **MECH-09:** area ladder's estimated XP/hour formula reportedly ranks broad high-level zones above genuine starter areas; area VNUM bounds are absent.
- **MECH-10:** quest catalog parser reportedly ingests area help pages and Ilist as quests and retains duplicates.
- Consumables and gear-source records reportedly remain unverified.

The reported counts and exact DB state must be rechecked against a read-only snapshot before migration or writes. Do not directly promote all Cartobot data into runtime tables without reconciling conflicts, incomplete exits, provenance, and schema constraints.

## 6. Knowledge-to-code findings

| Finding | Reported source location | Operational consequence |
|---|---|---|
| MECH-03 Druid SLIST parser | `parser.py:1366–1423` | Loses Pixie tongue and corrupts Orcish line. |
| MECH-04/05 class/skill mismatch | `skills.py`, `equipment.py:229,696` | Ghost skills/classes; Angel omitted; Trap abilities ignored. |
| MECH-06 map split-brain | `dod_master.db` cartobot_* vs local tables | Existing world map not consistently visible to runtime readers. |
| MECH-07 false claim conflicts | `knowledge.py:441,618–627` | Multiple valid command syntaxes flagged as contradictions. |
| MECH-08 unparsed knowledge | `knowledge_unparsed_segments` | Valuable rules remain inaccessible to planners. |
| MECH-09 area ladder ranking | `ladder.py:230–311` | Starter character can be directed toward unsuitable broad-level areas. |
| MECH-10 quest pollution | `quest_catalog.py:453–616` | Area names and Ilist treated as quests; duplicate quest rows. |
| MECH-11 consider phrase gaps | `combat.py:3025,3089`; hunting | Unsafe target assessment may miss DoD-specific danger phrases. |
| MECH-12 MinPos/style loss | skills schema; `combat.py:3670,3893` | Illegal casts/skills and reactive style failures. |
| MECH-13 practice semantics | `skills.py`; character creation | Repeated practice attempts and race/class naming mismatch. |
| MECH-14 kill-cap model | combat/DB kill history | Permanent mob blacklist instead of rotating cap behavior. |
| MECH-15 flee/recall/ferry | combat/survival | XP loss and travel stalls if behavior is not modeled. |
| MECH-16 deity/alignment | DB deities/alignment_rules; combat/survival | Queries return no rules; favor and racial restrictions not enforced. |
| MECH-17 hallucination/blindness | parser/equipment/mapper | Untrusted sensory text may corrupt persistent state. |
| MECH-18 layering (later game) | `equipment.py:125,353,1634` | Valid layered gear may be rejected. Document only until later-game phase. |
| MECH-19 enchanting (later game) | equipment/skills | Item eligibility/alignment effects must be preserved. Document only until later-game phase. |
| MECH-20 high-level area gates | ladder/mapper | Later Nexus/portal/fly routing. |
| MECH-21 Glory/non-tradeable gear | supplies/quests | Later reward and item ownership constraints. |

## 7. Cartobot comparison — critical provenance caveat

Hydrogen compared Squishums against `cartobot/dodbot.py` and `cartobot/README.md`, described as the on-disk older source associated with progression to Level 53. Hydrogen explicitly reported that `cartobot-src (3).zip` was absent from its inspected workspace.

**This does not satisfy the project's authoritative Cartobot (3) requirement.** The director has designated Cartobot (3) as the primary comparator. The comparisons below are useful hypotheses and may be retained as provisional observations, but must not be treated as final Cartobot (3) findings until the exact source is obtained and inspected.

Reported older-Cartobot advantages include:
- Calibrated two-axis consider phrases and a guard for unknown consider results.
- Rolling killed-mob-kind cap and rotation rather than permanent blacklist.
- Flee then step away from the fight-room exit graph; avoid recall during combat.
- Hallucination and blindness protections.
- More complete deity/favor, ferry, bank, and travel workflows.
- More detailed gear swapping and weapon proficiency behavior.

Reported Squishums advantages include stronger item stat scoring and an implemented remove/repair/rewear flow. Validate these claims against the exact Cartobot (3) source before prioritizing ports.

## 8. Prioritized remediation

### P0/P1 — Level 1–20 blockers
1. **INT-06/T-02:** make restock-heals fail closed; damaged character without heals must rest/recover, never fall through to training/hunting.
2. **INT-08/T-10/T-11:** remove unconditional success truth; record no-target/trainer-not-found/no-op outcomes as failures or non-progress, never success.
3. **INT-07/T-03 and MECH-13:** unknown practice points or unmapped trainer must not pre-empt starter exploration/hunting; model one-practice semantics.
4. **INT-10 and MECH-09:** select targets and areas at room/mob granularity; repair starter area ranking and exclude broad-level catch-alls/help-topic ghosts.
5. **INT-09/T-09:** filter incomplete/conflicted exits and enforce one-way/recall safety.
6. **MECH-11:** parse DoD consider experience and strength phrases; unknown consider remains unsafe.
7. **MECH-03 and MECH-12:** restore full SLIST parity and preserve MinPos/style before action dispatch.
8. **MECH-10:** clean quest-catalog extraction so area help and Ilist do not masquerade as quests.
9. **MECH-17:** protect persistent state from hallucinated/blind sensory output.
10. **INT-11:** request fresh authoritative score after level-up and verify DB synchronization.

### P2 — Midgame
- MECH-06 reconcile Cartobot world data into runtime access paths using provenance-aware migration and discrepancy resolution.
- MECH-14 implement the verified rolling kill-cap behavior.
- MECH-15 improve flee/step-away, ferry waits, and safe travel.
- MECH-16 populate and apply verified deity/favor/alignment/racial rules.
- MECH-07/08 repair false conflict detection and parse high-value unparsed mechanics.

### P3 — Later game (document only; do not implement now)
- MECH-18 layered equipment and layer-order semantics.
- MECH-19 class/level/item/alignment-aware enchanting.
- MECH-20 high-level area gates and portal/fly routes.
- MECH-21 Glory spending and non-tradeable enhanced equipment.

## 9. Required regression tests and acceptance criteria

Hydrogen proposed the following tests; they are recommendations, not tests already written or passed:
- Full 13-class SLIST parity: exactly 1,395 source entries, Druid 139, both Orcish and Pixie preserved; MinPos/style populated from the appropriate source capture.
- DoD consider phrase safety: fortress/bit-of-luck/very-powerful examples rejected as unsafe; unknown descriptions remain guarded.
- Level 1–5 and 5–12 ladder sanity: starter areas rank first; no help/quest names or broad 0–115/1–50 catch-all outrank them.
- Quest catalog excludes area help, Ilist, and duplicate Kill Yigos.
- MinPos/style precheck: ability style is corrected before use; no server rejection used as the normal discovery method; Berserk blocked when escape is required.
- Kill-cap rotation: a capped mob kind becomes eligible again after the verified number of other mob kinds.
- Blind/hallucination guards: preserve last known weapon; do not persist hallucinated room/item state; fevered sleep refusal falls back to rest.
- Multi-syntax knowledge: valid alternate syntaxes do not self-conflict.
- INT-06/07/08 regression tests listed in the interim engineering report.
- Graph integrity tests reject incomplete/conflicted exits.

No claim is made that these tests have been implemented or passed.

## 10. Mechanics reference for future ChatGPT reviews

1. DoD practice is reportedly once per skill unlock, then proficiency grows through use; TRAIN is not functional.
2. MinPos and fighting style are decisive ability constraints; Berserk prevents fleeing.
3. Consider has both experience and strength axes; DoD phrases must be recognized.
4. XP diminishing returns reportedly use a rolling mob-kind cap, not a permanent blacklist.
5. Do not recall during combat; safe flee/step-away behavior matters.
6. Alignment changes, racial min/max alignment, and mental recovery interact.
7. Deity/favor can affect corpse recovery and recall; corpse-decay help sources conflict.
8. Mental state and blindness can make sensory output unreliable; protect persistent map/inventory/equipment data.
9. DoD remort is called DUALCLASS; preserve its exact rules and consequences.
10. Large imported map/skill/help datasets are not proof that runtime consumers use them.
11. Equipment layering and enchanting are later-game capabilities and must not distract from Level 1–20 survival.
12. Cartobot (3) remains the authoritative comparator; an older local Cartobot copy is not a substitute.

## 11. Open verification requirements

Before treating this audit as accepted:
- Pin exact repository SHA and database snapshot hash used by Hydrogen.
- Reproduce the code findings at those exact lines.
- Reconcile every claim with original help/SLIST/log sources, including ambiguous or contradictory sources.
- Obtain the exact Cartobot (3) source and repeat the comparison against it.
- Validate database row counts and table emptiness from a read-only DB snapshot.
- Distinguish live-verified behavior from transcript evidence, code inference, user-reported mechanics, and unverified older-Cartobot behavior.
- Have Claude review overlapping code findings as part of COORD-002 without duplicating the source-corpus investigation.
- Convert only accepted findings into implementation tasks with one owner and explicit regression criteria.

## 12. Status and change log

Hydrogen reports this was a read-only investigation and that no workspace files, tests, databases, branches, PRs, or live sessions were modified. It reports 29 files inspected, with some failed reads/listings; this limits any claim of exhaustive source coverage.

- **2027-01-01:** Interim mechanics and knowledge-integrity audit received and recorded. Findings MECH-01..MECH-21 preserved as report-derived pending independent verification. No production changes authorized by this report.
