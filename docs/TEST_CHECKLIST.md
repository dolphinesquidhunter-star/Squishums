# Dawn of Demise Bot — Acceptance & Test Checklist

## Part A — Safety, CommandGate, Survival, Prompt & Credentials
- [ ] `python -m unittest discover -s tests -v` passes all tests across `command_gate`, `survival`, `prompt_manager`, `config`, `parser`, `crawler`, `mapper`, `catalogue`, and `brain`.
- [ ] `CommandGate` is the ONLY command path; max 3 identical sends in 30s without fingerprint change `(room_vnum, hp, resource, inventory_count, last_prompt)`.
- [ ] Failure registry (`You do not have that item`, `You can't`, `You don't see`, `Huh?`, `Nothing happens`, `You failed`) triggers `30s -> 2m -> 10m` cooldowns; spam warning triggers CRITICAL log + 5-minute lockout; refused moves mark exits blocked.
- [ ] `SurvivalPlanner` never uses bare hardcoded `eat bread` or `drink`; checks inventory confirmation, room food, `create food`, Avatar of Hilorex, and body-part cooking in order.
- [ ] `PromptManager` reads `help config` and confirms options before sending any `-pager`/`+prompt`/`+autoexit`/`+telnetga` flags, saves original `prompt`/`fprompt`, and restores them on `#botrestoreprompt`.
- [ ] `dod_profiles.json` contains no secrets; `dod_local_credentials.json` is ignored by `.gitignore`.

## Part B — Catalogue, Mapper & Crawlers
- [ ] Replay 5-kill log populates `mobs`, `mob_spawns`, `kill_history`, `mob_xp_baselines`, and `mob_drops` without storing coin drops as items.
- [ ] `cast 'identify'` stores full raw text, parses stats/capacities, flags unrecognized lines to `unknown_lines`, and NEVER spends Vampire/Demon `bp` below the safety buffer.
- [ ] Shop `list` command populates `shops` and `shop_items`.
- [ ] `WorldMapper` explores 100 rooms with zero desync and discovers/logs secret exits.

## Part C — Hardened Combat & Survival Engine
- [ ] Every combat command routes through `CommandGate`; failed commands (resource/position/target/unknown skill) are logged, put on cooldown, and replaced cleanly.
- [ ] Normal + combat prompts, enemy conditions, damage lines, and mid-fight mob arrivals update HP%, resource%, enemy count, and round timing.
- [ ] `help wimpy` and `help flee` are read first; flee triggers only on life-or-death thresholds (HP < 35% or outnumbered).
- [ ] `bp` refills early using class-learned methods (e.g. `absorb` for Demon) and never hits 0 for Vampires/Demons.
- [ ] Forced death starts 15-minute corpse recovery race using shortest verified path (`get all corpse`, `wear all`) or deity supplication when blocked/dangerous/low time.
- [ ] Repeat-kill XP penalty triggers alignment-safe ~25-mob variety cycle and logs recovery in `variety_cycles`.
- [ ] Every fight logs to `combat_logs`.

## Part D — Skills & Training (`dod_bot_pkg/skills.py`)
- [ ] Reads `help practice` first, locates class trainer dynamically from map + help text (never hardcoded), travels via verified shortest path, and spends practice points in priority order (`survival` -> `combat` -> `utility`) up to adept percent.
- [ ] Builds per-class combat rotation from `combat_logs` & `skill_performance` (pre-fight buffs, heals when needed, best damage per resource used), excludes actions that breach Vampire/Demon `bp` buffer, and auto-replans when new skills unlock.
- [ ] Updates skill priorities after every fight using time to kill, resource waste, and XP gained (including repeat-kill penalty).

## Part E — Equipment (`dod_bot_pkg/equipment.py`)
- [ ] Scores items from `item_stats` (`AC`, core stats, `hitroll`, `damroll`, `hp`, `resource`) weighted by class and level, and refuses class/alignment/level restricted items.
- [ ] Auto-equips upgrades (`wear`/`wield`/`hold`), keeping old gear until the replacement is confirmed worn.
- [ ] Enforces the 20-item carry limit and weight limit (`carrying(N/20)` / `Weight: X (max Y)`) by buying/using bags, stowing spare gear, selling junk at shops, and refreshing `gear_want_list` from `mob_drops` and `shop_items`.
- [ ] Casts `identify` only when resources allow; falls back to `examine`/`compare`/`value` and flags unidentified items instead of guessing.



## Part F — Staged Live Verification
See [LIVE_TEST_PLAN.md](LIVE_TEST_PLAN.md) for the full test matrix, exact registered test IDs, safety tiers, PowerShell bridge calls, manual transaction tests, progression checkpoints, and pass/fail evidence rules.
- [ ] Targeted verifier selection accepts only registered `test_ids`; unknown/empty selections are rejected and never fall back to running all tests.
- [ ] A targeted report lists only the selected test scope and does not present unrelated historical ledger entries as part of that batch.
- [ ] Batch A local bridge, persistence, provenance, CommandGate, and offline simulation checks complete.
- [ ] Batch B authenticated live read-only perception and knowledge checks complete with server-correlated evidence.
- [ ] Batch C controlled safe navigation and return checks complete with room/vnum/vitals verified before and after.
- [ ] Batch D conditional healing/light recovery checks complete only when naturally eligible; no artificial injury or unnecessary consumable use.
- [ ] Batch E supervised one-target combat observation completes with safety thresholds respected and combat evidence persisted.
- [ ] Manual purchase/sale tests verify item transfer and wallet debit/credit independently; ambiguous purchase responses are never retried.
- [ ] Manual skill training and quest acceptance/completion tests verify actual skill/quest state changes and reward receipt.
- [ ] Supervised progression windows pass 10/30/60-minute endurance checks and checkpoints at levels 10/25/50/75/80/90/100.
- [ ] Death/corpse recovery, dangerous encounters, boss handling, and remort remain separate opt-in tests; no live destructive test is inferred from offline coverage.
