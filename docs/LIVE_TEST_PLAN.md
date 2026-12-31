# Live Acceptance Test Plan — Dawn of Demise / Squishums

## Purpose and evidence standard
This plan separates offline regression, local bridge verification, authenticated live MUD observation, controlled state-changing checks, supervised combat, and long-running autonomous progression. A PASS requires server-derived evidence of the intended result; sending a command or receiving a generic `Ok.` is not success. Never promote replay/simulation results to live evidence.

All tests run through the existing BotBrain → Mudlet bridge → CommandGate path. Keep the unrestricted orchestrator stopped during verification. Keep `#botstop` available as the immediate abort. Use an isolated test database and a backup; do not overwrite the production DB, user logs, help captures, or profiles. Do not put passwords, bridge tokens, or credential files in reports or chat.

## Running a targeted verification batch
The local verifier endpoint is `http://127.0.0.1:4765` by default (use the configured bridge port if different). The bridge accepts a scoped `POST /bridge/verify/start` body with `test_ids`, `allow_state_changing`, `allow_combat`, `resume`, `force`, and `max_duration_sec`. The new `test_ids` filter executes only the requested registered checks, in registry order; unknown IDs and empty lists are rejected rather than silently running the full suite.

PowerShell example (run on the machine hosting BotBrain; keep the token local):
```powershell
$headers = @{ "X-Bridge-Token" = $env:DOD_BRIDGE_TOKEN }
$body = @{
  test_ids = @("bridge.transport_health", "bridge.ping_pong", "perception.score_stats")
  allow_state_changing = $false
  allow_combat = $false
  resume = $false
  force = $true
  max_duration_sec = 180
} | ConvertTo-Json -Depth 5
Invoke-RestMethod -Uri "http://127.0.0.1:4765/bridge/verify/start" -Method Post -Headers $headers -ContentType "application/json" -Body $body
```
Poll `GET /bridge/verify/status` until `running=false`, then retrieve `GET /bridge/verify/report`. The verifier leaves the kill switch active and the unrestricted orchestrator stopped at completion. If a bridge token is not configured, follow the local deployment's existing authentication configuration; never add a secret to the source code.

In Mudlet, keep the character logged in and connected with `#botconnect`. Do not start unrestricted gameplay with `#botstart` while a verification batch is running. `#botstop` remains the immediate abort. The verifier itself enables only bounded verification-mode CommandGate sends; it does not start the autonomous gameplay loop.

## Test batches

### Batch A — Offline and local safety baseline
Run the normal CI suite first:
```bash
python -m unittest discover -s tests -v
bun test tests/serverOps.test.ts
bun run lint
bun run build
```
Then target:
- `bridge.transport_health`
- `bridge.ping_pong`
- `persistence.raw_log_and_command_log`
- `persistence.sqlite_wal_integrity`
- `persistence.reconnect_reconcile`
- `knowledge.cartobot_provenance_audit`
- `navigation.blocked_exit_handling`
- `capabilities.equipment_loot_and_hunting_readiness`
- `safety.kill_switch_and_command_gate_live`
- `sim.telnet_replay_pipeline`
- `sim.closed_loop_scenarios`

Settings: `allow_state_changing=false`, `allow_combat=false`. These checks should not initiate navigation, combat, purchases, training, or other game-state changes. Replay/simulation results are labelled offline only.

### Batch B — Live read-only perception and game knowledge
- `bridge.command_correlation`
- `perception.prompt_sync`
- `perception.score_stats`
- `perception.equipment`
- `perception.inventory`
- `perception.room_and_exits`
- `perception.affects_and_skills`
- `knowledge.live_help_corroboration`
- `survival.light_and_satiety_check`
- `combat.consider_safe_mob`
- `capabilities.shops_and_currency`
- `capabilities.quests_and_clerks`
- `capabilities.skills_and_training`

Settings: `allow_state_changing=false`, `allow_combat=false`. Confirm every response belongs to the requested command, the prompt is captured, room identity and vitals agree with the live character, and parsed inventory/equipment/currency match what the server shows. A missing shopkeeper or ineligible mob should be BLOCKED/PARTIAL with the reason, not a false PASS.

### Batch C — Controlled navigation and position recovery
Run separately, in a known safe non-combat room with at least 85% HP and 40% movement:
- `navigation.standing_and_position_safe`
- `navigation.safe_step_and_return`
- `survival.safe_rest_and_stand`

Settings: `allow_state_changing=true`, `allow_combat=false`. The step test must use an already-mapped safe exit with a verified reverse route and return to the original room. Verify room vnum, room title, position, HP, movement, and exit state before and after. Abort if the destination is unsafe, the return edge is missing, an unexpected mob appears, or state desynchronizes.

### Batch D — Conditional survival actions
Run only when the relevant real condition naturally exists:
- `survival.light_recovery_live` — only when light is actually needed and a spare light is confirmed.
- `survival.healing_and_consumables` — only when HP is between 35% and 85%, out of combat, and a learned heal or identified healing item is available.

Settings: `allow_state_changing=true`, `allow_combat=false`. Do not deliberately injure the character or consume rare/expensive supplies merely to force eligibility. Verify actual HP/resource/inventory/affect changes, not command acknowledgement.

### Batch E — One supervised low-risk combat observation
- `combat.controlled_live_observation`

Settings: `allow_state_changing=true`, `allow_combat=true`, `max_duration_sec=90`. Preconditions enforced by the test include no existing fight, at least 90% HP, 50% movement, 40% class resource, BP buffer when applicable, a safe non-sanctuary target, and a conservative `consider` result. The current handler has a maximum six-step budget and attempts to flee below 65% HP or when the budget is exhausted. Supervise the character. Do not treat this as proof of dangerous-mob, multi-mob, boss, death, corpse-recovery, or remort handling.

### Batch F — Manual transaction verification (not yet automated in the verifier)
Perform only with a disposable/test character or after explicitly accepting the small in-game cost:
1. Capture `score`/wallet and `inventory` baseline.
2. At a confirmed shop, issue one low-cost purchase through the bot's normal guarded path.
3. Require an item-specific server delivery message; independently confirm the item appears in inventory and the wallet debit matches the server price/denomination.
4. Repeat neither the buy command nor any fallback if the acknowledgement is ambiguous. Reconcile with inventory and `score`.
5. For a low-value junk sale, verify the item disappears and the wallet increases by the correct amount. A merchant handing over coins is sale proceeds; a merchant handing over an item may be a purchase or a quest transfer, so bind the message to the actual command context and item.
6. Verify identification/equipping happens only after the item is present, and that the old gear is retained until the replacement is confirmed worn.

Record before/after inventory, equipment, wallet, server lines, command log, and ledger evidence. Do not use high-value gear or unique quest items.

### Batch G — Training and quest transaction checks (manual until separately automated)
- Training: capture `practice`/skill list and practice-point balance; train one unlocked, untrained, eligible skill at its verified trainer; confirm the skill percentage rises and the practice-point balance falls by the expected amount. Never guess trainer commands or train above the verified adept cap.
- Quest: capture `quests` and relevant quest-giver state; accept one known safe starter quest; verify journal/quest state changes; complete its actual objective; return to the correct giver; verify explicit completion and reward. A handoff message must be interpreted in the command context, not treated as proof of purchase by itself.
- Equipment: after a verified item acquisition, identify it if safe, compare against the equipped item, equip only if legal and better, then re-read equipment to confirm the slot. Verify class/stat/level restrictions and 2H/shield compatibility.

### Batch H — Supervised autonomous progression and endurance
This is a separate gameplay run, not a verification batch. Start with a 10-minute supervised window in a known safe starter area. Extend to 30 minutes, then 60 minutes only after the prior window has no unresolved safety or state-integrity defects. At each window record:
- starting/ending level, XP, XP-to-next-level, HP/resource/movement, wallet, room, inventory, equipment, skills and quest state;
- kills, successful/failed actions, combat rounds, damage received/dealt, flee count, deaths, corpse recovery, consumables spent, purchases/sales, trainer visits, rooms mapped;
- time spent idle/resting/travelling/fighting, XP per minute, commands per kill, repeated-command blocks, parser/capture failures, recovery attempts and time-to-recover;
- whether the character is genuinely progressing or stuck repeating a loop.

Mandatory checkpoints: level 1 baseline, then 10, 25, 50, 75, 80, 90 and 100. At each checkpoint stop and verify score, skills/spells unlocked, gear legality, resource strategy, area safety, and next-level XP trend before continuing. Do not skip a failed checkpoint to reach a higher one. Remort is a separate acceptance gate after the first level-100 character and a second eligible level-100 character; do not execute the remort transition until the user explicitly approves it.

## Pass/fail rules
- PASS: server response and independent postcondition both match; state persisted; no safety gate was bypassed.
- PARTIAL: useful evidence exists but a prerequisite, second source, or postcondition is missing.
- BLOCKED: a safety or environmental prerequisite is absent; this is not a defect by itself.
- FAIL: a valid test precondition was met but observed behavior contradicts the expected result, state corrupts, or an action falsely reports success.
- NOT_TESTED: no qualifying run/evidence exists.

For every FAIL, preserve the exact sanitized server lines, command, character level/class, room vnum, before/after state, relevant DB rows, and a minimal reproduction. Fix one defect class at a time, rerun its targeted batch with `force=true`, then rerun Batch A and Batch B before resuming longer autonomous progression.

## Current coverage gaps
The registered verifier currently has 31 checks. It does not yet automatically exercise a real shop purchase/sale, successful skill training, quest acceptance/completion/reward, full mapping endurance, multi-level progression, death/corpse recovery, boss/ambush behavior, or remort. Those remain explicit manual or future automated acceptance tests; never infer they passed from the current registered suite.
