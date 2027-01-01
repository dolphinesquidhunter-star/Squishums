# ChatGPT Independent Code Audit — AUD-001
**Date:** 2027-01-01  
**Repository:** `dolphinesquidhunter-star/Squishums`  
**Inspected ref:** `main`  
**Exact commit:** `4385d0ddcbd5dd34f79ee9a22b623421216fe49a`  
**Review type:** Static source inspection and test-coverage review  
**Changes made:** None to production code, tests, DB, credentials or live game. No tests were executed by ChatGPT in this audit.

## 1. Scope and evidence limits
Inspected current-main implementations of `planner.py`, `hunting.py`, `combat.py`, `orchestrator.py`, `area_readiness.py`, and `db.py), plus relevant tests in `test_combat.py`, `test_supervisor_and_hunting.py`, `test_autonomous_hunting_pipeline.py`, `test_phase2a_combat_intelligence.py`, and `test_orchestrator.py`. The source was fetched from the pinned main commit; file blob SHAs are listed below.
This is code-inspected evidence, not runtime proof. I did not execute the Python suite, inspect the live DB, access the MUD connection repository (not yet identified), or send game commands. Cartobot (3) remains the required behavior comparator; the audit below primarily establishes Squishums code paths and their internal inconsistencies.

## 2. Findings
### AUD-001 — Critical: mandatory healing reserve can fall through into optional tasks
**Evidence:** `planner.py:908-937`. When area readiness returns `recommended_action=restock_heals`, the planner tries `supplies.needs_restock()`. If no plan is returned, it only returns a rest task when reasons match a limited `has_vital_deficit` prefix list. The `no_heal_reserve` reason produced by `area_readiness.py:930-934` is not in that list. The planner can therefore continue to remort/training/other tasks and eventually hunting despite an explicit `continue=False` and missing healing reserve.
**Cross-reference:** Hydrogen INT-06 / T-02; mechanics report MECH-02/early survival.
**Required repair:** Make all mandatory readiness failures terminal for optional planning. If healing reserve is insufficient and no valid restock action exists, return a safe rest/stop/alert task; never fall through to hunting.
**Regression cases:** no heal spells/potions + no shop/restock plan; no heal reserve + unknown HP; restock plan exists but purchase fails; valid reserve allows hunt. Assert no kill command is dispatched on blocked states.

### AUD-002 — Critical: missing room identity is converted into permission to hunt
**Evidence:** `hunting.py:1705-1724` returns `action='in_room'` and a target keyword when `room_key` is absent. `planner.py:1949-1995` converts that action into a hunting task. `combat.py:3029-3050` only checks no-combat status when an effective room key exists; a missing key skips that check. The target can therefore reach combat without proof of the character's room/VNUM.
**Cross-reference:** T-05/T-08 room identity and CommandGate location fingerprint; related to user requirement for verified room identity.
**Required repair:** No verified room identity, no new engagement. Return a state-recovery/LOOK/score-sync task, not `in_room`. Make combat validation reject missing room key/VNUM for new fights.
**Regression cases:** missing room_key; stale room_key; prompt VNUM mismatch; no room row; valid verified room. Assert no `kill`/combat action on all invalid cases.

### AUD-003 — High: room danger checks differ by acquisition path
**Evidence:** `plan_target_acquisition()` at `hunting.py:1718-1745` checks room `dangerous` and `aggro_on_entry`, and checks bystanders. Generic `pick_target()` at `hunting.py:849-879` checks no-combat and bystanders but does not apply the same explicit room-danger/quarantine checks. `CombatEngine.validate_target_safety()` at `combat.py:3029-3112` checks no-combat and mob-specific exclusions but does not check room `dangerous` or `aggro_on_entry`. This permits different safety policy depending on whether planner chose a resolved target or generic room hunt.
**Required repair:** One shared fail-closed `validate_room_for_new_combat(room_key, state)` must be called by every acquisition and combat-entry path. Include room quarantine, dangerous, aggro_on_entry, no-combat, expected VNUM and room identity. Do not duplicate divergent partial checks.
**Regression cases:** each room flag through generic pick, explicit target, variety cycle, and direct combat entry.

### AUD-004 — High: crowd safety is HP-dependent and counts all presence entries as mobs
**Evidence:** `hunting.py:684-738` gathers every parsed presence entry and persisted `mobs_seen_json` entry; it does not exclude service NPCs, guards, quest givers, players or corpses at this stage. `hunting.py:804-825` blocks five or more entries only when HP fraction is below 80%; unknown HP defaults to fraction 1.0. Thus the same room can be allowed at full/unknown HP and blocked while wounded, and non-combatants can inflate the count.
**Cross-reference:** Cartobot (3) `guard_here()` and crowd policy; previous audit found the bridge branch changed the threshold but did not solve classification.
**Required repair:** Define and test the crowd rule from actual DoD evidence. Separate combat-capable hostile mobs, neutral NPCs, guards, players and corpses. Evaluate guards independently. If the intended rule is Cartobot's five-mob cap, apply it consistently rather than only below 80% HP; unknown classification should not silently count as safe.
**Regression cases:** 5 hostile mobs at full/low/unknown HP; 4 hostile + 4 service NPCs; guard plus one weak target; players/corpses in look output.

### AUD-005 — High: historical room observations are promoted to current mob presence
**Evidence:** `hunting.py:1434-1460` reads a room's stored `mobs_seen_json` and immediately marks matching candidates `confirmed_present`, `respawn_ready=True`, `live_room_seen=True`. The `rooms` schema has `last_seen` (`db.py:820-835`), but this candidate path does not apply an age/TTL check to the mob observation itself. `db.py:5597` preserves previous `mobs_seen_json` when a new observation is empty unless `replace_mobs_seen=True`. A stale historical mob list can therefore be treated as a live spawn and outrank newer evidence.
**Impact:** unnecessary travel and repeated failed target acquisition; can create loops or false availability, though the fresh `consider` step may prevent an actual attack when the mob is absent.
**Required repair:** Store per-room mob observation timestamp/provenance and expire or downgrade stale presence. Empty complete LOOK observations must clear current presence while preserving spawn history separately. A historical spawn is not a current occupant.
**Regression cases:** old mob list + fresh empty LOOK; stale room last_seen; imported Cartobot room; fresh live sighting; killed mob followed by empty observation.

### AUD-006 — Critical: variety-cycle bypasses normal target safety and confirms kills too loosely
**Evidence:** `combat.py:4485-4598` sends direct `kill {keyword}` commands for candidate names without routing each candidate through normal target acquisition, room safety, fresh `consider`, target presence, or the regular combat decision path. It counts a candidate as killed if any returned event is `combat_kill` or `combat_xp`, or if text contains `is dead` or `receive ... experience`; this does not prove that the named candidate died. It can attribute unrelated XP to the candidate. The orchestrator travels only the first candidate's path before passing the entire candidate list to the cycle (`orchestrator.py:2040-2070`).
**Cross-reference:** INT-08 truthful outcomes; T-10/T-11; Cartobot comparator.
**Required repair:** Disable variety-cycle execution until it can invoke the ordinary verified one-target workflow. Process one candidate per room, confirm location, fresh consider, safety, fight, target-specific death and XP attribution before moving on. Never use XP alone as kill proof.
**Regression cases:** candidate in another room; candidate absent; wrong mob generates XP; kill refused; guard candidate; danger room; no room identity; kill output with no death line.

### AUD-007 — High: consider subject matching is too broad for similar mob names
**Evidence:** `hunting.py:739-779`. `_consider_reply_matches_mob()` accepts a named subject when it shares any one non-stopword token with the mob name. Shared species/family words (e.g. hobgoblin) can associate a consider result for one named subtype with another. If no named subject words are extracted, generic text is accepted.
**Required repair:** Match distinctive identity tokens or normalized exact mob identity. If the server's consider text is generic and cannot identify the subject, retain it only when the command/response correlation proves the target, otherwise treat as unknown and do not use it as a verified rating.
**Regression cases:** hobgoblin sentry vs hobgoblin sergeant; orc thief vs orc scout; generic “perfect match”; “no match for X”; multi-line output.

### AUD-008 — High: area-level quest/catalog and average-level gates can hide safe rooms
**Evidence:** `hunting.py:1482-1494` rejects spawn candidates when `evaluate_area_for_mapping(area).safe` is false; `hunting.py:1582-1704` applies area filtering to discovery/frontiers; `area_readiness.py:496-767` can mark an entire area unsafe using average/recommended/ladder level and quest_catalog mobile ratings. The catalog scan applies a rating to an area when title/keyword/linked area matches. This can suppress a safe room and a weak mob because another wing or a polluted quest record rates the whole area as difficult.
**Cross-reference:** INT-10; MECH-09 and MECH-10.
**Required repair:** Keep true hard area restrictions (documented level gates, no-combat/forbidden flags, verified lethal hazards) as hard gates. Treat coarse area averages and quest-catalog hints as ranking priors; then evaluate room, occupants, target-specific consider, exits and recent deaths. Do not allow uncertain/polluted catalog data to erase safe room candidates.
**Regression cases:** area has one lethal wing and one verified safe wing; polluted quest catalog rating; explicit hard area gate; safe room with low-level mob; unknown area data.

### AUD-009 — High: unknown practice points are treated as permission to train
**Evidence:** `planner.py:955-982` enters skill-training selection when `practice_points is None or int(points)>0`. Unknown is therefore treated as potentially positive. If the skill list has untrained entries, planner can schedule training even though no positive practice balance is known; the trainer path may then fail/back off.
**Cross-reference:** Hydrogen INT-07 / T-03.
**Required repair:** Only schedule skill training when authoritative practice points are known and positive, or when a fresh practice command explicitly proves availability. If unknown, synchronize score/practice or defer; do not assume.
**Regression cases:** points None/0/positive; unknown trainer; no guildmaster in room; practice output confirms cap/no points.

### AUD-010 — High: combat with unknown maximum HP is explicitly allowed to continue
**Evidence:** `combat.py:875-990` sets `hp_pct=None` when max HP is unknown, then only evaluates low-HP threshold inside `if hp_pct is not None`. No unknown-HP flee/stop branch exists in current main. `tests/test_combat.py:403-431` explicitly asserts that `should_flee()` returns false for hp_max NULL/0 while hp_cur=15.
**Disposition:** This is an explicit safety-policy conflict, not a hidden implementation accident. The test currently codifies “do not infer 100 max HP and do not flee” rather than “unknown vitals fail closed.” The project needs a clear decision: during an active fight, should unknown HP force a safe pause/telemetry refresh, or is continuing with burst/outnumbered-only protections acceptable? Do not silently change the test expectation. My recommendation is to pause new combat actions and attempt safe telemetry refresh; if no safe refresh is possible, apply the documented emergency policy.
**Cross-reference:** T-02 / INT-06 safety family; bridge branch reportedly adds `hp_telemetry_unknown` behavior, but that change is not on main.

### AUD-011 — High: pre-combat buffs are not applied to ordinary fights
**Evidence:** `orchestrator.py:2150-2190` builds combat rotation for each hunt, but calls `apply_pre_combat_buffs()` and `use_frenzy_warcry()` only when target is classified as boss or tactical override requests a pre-buff. The SkillsManager rotation has a `pre_combat_buffs` collection, but ordinary orchestrator path does not generally apply it. Bark Skin is a user-confirmed defensive buff and should be considered when class-legal, unlocked, affordable, and position-legal.
**Required repair:** Define an ordinary pull preparation policy driven by SLIST/help legality, buff duration/cooldown, cost, current affect state and threat. Apply only when beneficial and verified; never cast blindly.
**Regression cases:** eligible defensive buff on/off; already active; no resources; fighting position restriction; class not eligible; no pre-buff needed.

### AUD-012 — Medium: room mob lists are not timestamped separately from room metadata
**Evidence:** `db.py:820-835` room schema stores `last_seen` for the room but no `mobs_seen_at` or equivalent. `db.py:5597` retains prior mob list on empty update unless caller opts into replacement. Candidate code uses the list as current presence. This schema conflates room knowledge and current occupancy.
**Required repair:** Separate static room identity/map data, historical spawn knowledge, and current occupancy observation. Add observed_at/provenance/confidence per spawn/occupancy record; don't make room refresh erase map facts.

## 3. Test coverage review
- `tests/test_combat.py:286-354` tests variety-cycle alignment and logs using a transport that returns the same generic “target is DEAD” + XP output for every command. It does not assert each candidate is in the current room, fresh-considered, safe, or target-specifically killed.
- `tests/test_combat.py:403-431` intentionally asserts no flee on unknown HP maximum. This should be an explicit director policy decision, not an accidental assumption.
- `tests/test_supervisor_and_hunting.py:50-170` exercises a room with many presence entries at full HP, but not the five-mob wounded rule or filtering of service NPCs/players/corpses.
- `tests/test_autonomous_hunting_pipeline.py:553-639` verifies a stale spawn record is corrected when the bot arrives and finds no mob. It does not cover an old `rooms.mobs_seen_json` list being promoted to a fresh confirmed spawn before travel.
- No test was found in the inspected files for missing room identity flowing through `plan_target_acquisition → planner → combat` and proving no command is sent.
- Existing tests prove several useful normal paths, but do not close the high-risk failure paths above.

## 4. Source file hashes at inspected main SHA
- `dod_bot_pkg/planner.py`: `1cc546156ef8862fe89ad826c144d306cd4804d1`
- `dod_bot_pkg/hunting.py`: `3427660182948267c2f2c14d36109ed669f8d1ec`
- `dod_bot_pkg/combat.py`: `9758c540b73b78a07403935f52ae961fe6727056`
- `dod_bot_pkg/orchestrator.py`: `b6ecff142decebc3350557e126405af7f1628338`
- `dod_bot_pkg/area_readiness.py`: `9fdda72e68f1aa54c41fddc443c1e1d4e8ee9ce1`
- `dod_bot_pkg/db.py`: `514f0b9e89ec5066079beefc85b4627c4f10242e`
- `tests/test_combat.py`: `d22c51422e509a067800ef10a1bd4ddc14b0e082`
- `tests/test_supervisor_and_hunting.py`: `39fa653749036006223a1e64370c0145e4f66a4a`
- `tests/test_autonomous_hunting_pipeline.py`: `1def4ac8abdf6fb30bad52259a2f8e56aaa94605`
- `tests/test_phase2a_combat_intelligence.py`: `f6bd8a562cb196b17576a135e7add8d15cde0fad`

## 5. Recommended order
1. AUD-001 mandatory healing gate.
2. AUD-002 verified room identity / no-location fail-closed.
3. AUD-003 central room safety validation.
4. AUD-006 disable or rewrite variety cycle to use ordinary verified combat.
5. AUD-004 crowd classification and guard policy.
6. AUD-007 consider identity/freshness.
7. AUD-008 room-level rather than coarse area-level candidate evaluation.
8. AUD-009 unknown practice-point pre-emption.
9. AUD-005/AUD-012 occupancy freshness model.
10. AUD-010 unknown-HP active combat policy decision.
11. AUD-011 ordinary pre-combat buff policy.

Do not start overlapping edits until Claude COORD-002 is reconciled and the project director authorizes the repair batch. Preserve all existing INT/T/MECH IDs; cross-reference AUD IDs rather than renumbering them. First gameplay proof remains one server-confirmed autonomous kill, verified XP and fresh score/level.

## 6. Disposition
This report is a static, pinned-main code audit. It identifies confirmed code paths and test gaps, not a claim that any defect has been reproduced live. No production changes or live commands were made. Claude should independently challenge the findings; Hydrogen should implement only the approved subset after reconciliation.

## AUD-009 — correction after complete authoritative help-corpus review
### Game-side source of truth
The complete 822-topic help sweep was read from Library file `egg (1).txt` (17,082 lines; explicit completion marker `ALL 822 HELP FILES COMPLETED` at line 17081). The `HELP PRACTICE` entry at request 580/822 says bare `PRACTICE` reports current skill/spell proficiency and **can be checked anywhere**. `PRACTICE <skill>` is the spending operation and requires a guild master. `PRACTICE SHOW` supports category-specific listings. `HELP SKILLS` directs players to `practice` for current learned abilities and `SLIST` for class unlocks. A captured runtime log shows explicit `You have 3 practice sessions left.` and `You have 0 practice sessions left.` lines.
Therefore, there is no game-mechanics justification for treating the practice-session balance as inherently unknown. `None` is a bot synchronization/freshness failure, not a game state.
### Refined code defect
- `skills.py` blob `1addbdfc030bc077ce6e703172e6f11411ec5a4d`: bare-practice parsing exists, but `sync_practice_status()` accepts parsed skill rows without requiring a parsed session count. `train_unlocked_skills()` catches a failed bare-practice query and continues; `None` does not stop its practice-spending loop.
- `planner.py` blob `1cc546156ef8862fe89ad826c144d306cd4804d1`: explicitly allows training when `practice_points is None`.
- `brain.py` blob `2c2c9b78b07a153dca026ebb3b55f10333a71f9a`: startup/reconnect call sync, but startup ignores the result; no hard gate ensures the count was actually refreshed.
- `skills.py` level-up handling deliberately writes practice points to NULL when the old value is zero/falsey, then calls training, instead of first requiring an authoritative post-level-up bare-practice result.
- `tests/test_skills.py` blob `7970a1b8ad4b63cbc27fff35aaece081a24d36ce` covers successful count refresh and a happy-path level-up; it lacks negative tests proving incomplete/failed sync prevents every spend command.
### Required acceptance behavior
1. Bare `practice` must be queried at startup, reconnect, immediately after level-up and before each practice batch; it is not trainer-gated.
2. Sync is valid only when the exact current character/class response includes an explicit parsed practice-session count. Parsed skill rows alone are not sufficient.
3. Query failure, timeout, partial output or missing count must block training and trigger a safe refresh/retry. It must not schedule travel to a trainer merely to inspect points.
4. Planner may schedule spending only for a fresh, authoritative balance greater than zero. Zero means stop spending; NULL/stale means synchronize, never permission to spend.
5. Refresh the authoritative count after each spending command/batch before sending another spend command.
6. Level-up must not set the balance to NULL and proceed. Query and persist the server-reported count first.
7. Add regressions for positive/zero counts, anywhere query, missing count with skill rows, truncation, transport failure, reconnect failure, level-up, and `None` -> zero spend commands.
**Status:** AUD-009 remains High; description corrected from generic unknown-balance permission to a precise sync-completeness/fail-open defect. No implementation or tests were performed in this audit update.

## 2027-01-01 execution update — AUD-009 remediation PR #69
- Revalidated the `main` baseline at `4385d0ddcbd5dd34f79ee9a22b623421216fe49a` and confirmed the AUD-009 fail-open behavior in `dod_bot_pkg/skills.py` and `dod_bot_pkg/planner.py`.
- Opened draft PR #69: https://github.com/dolphinesquidhunter-star/Squishums/pull/69 (branch `chatgpt/aud009-practice-balance-fail-closed-20270101`).
- Current PR changes require an explicit server-reported practice count for successful sync, gate skill training on a fresh query, invalidate stale cached counts after query failure, refresh after each successful spend, remove local count decrement assumptions, and remove the level-up NULL-reset behavior. Added a regression for skill-list output without an explicit count.
- PR currently changes `dod_bot_pkg/skills.py` and `tests/test_skills.py`. The planner's separate `practice_points is None` eligibility condition is confirmed on `main` and remains an open follow-on within AUD-009; it has not yet been changed in PR #69.
- Exact-head GitHub Actions runs and commit status checks were not returned. No local test suite was available or executed. PR remains draft and unaccepted; do not merge until tests run and edge cases are reviewed.
- No production DB, credentials, live game session, or `main` branch was modified. No DE content or features entered Squishums.
