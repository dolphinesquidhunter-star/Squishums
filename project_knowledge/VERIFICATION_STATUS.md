# Verification Status — Evidence Required

## Status categories
- **LIVE VERIFIED:** demonstrated in the actual game through the intended runtime.
- **OFFLINE VERIFIED:** passed faithful offline/integration scenarios; not proven live.
- **IMPLEMENTED, UNVERIFIED:** code exists but behavior has not been adequately exercised.
- **PARTIAL:** some prerequisites or paths work; gaps remain.
- **UNKNOWN / BLOCKED:** evidence is insufficient or environment prevents verification.

## Historical project reports (not current guarantees)
Prior handovers reported 443, 453, and later 454 Python unittest passes at different points; TypeScript `tsc --noEmit` and production build passed in one reported state; Cartobot import snapshots included 37 areas, 2,291 rooms, 5,858 exits, approximately 997 mobs, and 601 items; a research character Kaelindra (Half-elf Ranger) was level 2 with 2,000 XP in Hobgoblin Keep room 1731; local BotBrain/Mudlet bridge connectivity was reported working; earlier cloud-side live Telnet attempts were blocked by network access limitations. These are historical reports. Re-run relevant tests on the current commit.

## Verification matrix
| Capability | Existing evidence | Current status in this handover | Required next proof |
|---|---|---|---|
| Character creation | Historical tests and source leads | UNKNOWN | Inspect current tests and logs |
| Slist/MinPos | Real capture exists; parser integration needs proof | PARTIAL/UNKNOWN | Parse and exercise actual brain |
| Food/survival | Failure scenario reported | PARTIAL | Verify source priority and outcome |
| Consumable safety | Unsafe selection paths reported | UNKNOWN | Enforce universal safety gate |
| Equipment optimization | Individual-stat scoring reported | UNKNOWN | Full legal-set comparison |
| Combat | Historical tests reported | UNKNOWN | End-to-end safe target test |
| Quests/progression | Historical tests/logs exist | UNKNOWN | Longitudinal progression proof |
| Economy | Currency/shop discrepancies reported | UNKNOWN | Verify worth/score and sale outcome |
| Corpse recovery | Conflicting help evidence | UNKNOWN | Use natural-death logs only |

Attach exact commit SHA, test commands, pass/fail totals, and evidence references to each update. Separate manual live actions from autonomous live behavior. Offline success never implies live success. Do not claim level-100 capability without demonstrated evidence.
