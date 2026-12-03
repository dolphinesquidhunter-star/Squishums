# Sample MUD Outputs Needed (To Confirm Unverified Formats)

Per Global Rule 2, nothing is invented or guessed. When first running on the live server, please paste raw Mudlet logs for any formats that differ or appear in `unknown_lines`:

1. **`help config`** and **`config`** — to confirm exact toggle flags (`-pager`, `+prompt`, `+autoexit`, `+telnetga`, etc.).
2. **`help prompt`** and **`score`** — to verify `%r`, `%b/%B` (bp), `%p/%P` (psi), and `%a` tokens across all 13 classes.
3. **`prompt`** and **`fprompt`** (no arguments) — to confirm exact output formatting when inspecting existing player prompts before saving.
4. **Refused `slist <other_class>`** — exact error text when checking another class's skill list.
5. **`areas`, `deities`, `quests`, `clans`, `socials`** — full sample blocks if column layouts differ from `{min max} Author Area`.
6. **Non-weapon/non-container `cast 'identify'`** outputs (armor, potion, scroll, pill, wand, staff, key) and **`examine` / `compare` / `value`** outputs.
7. **Shop `list`** outputs across different Dawn of Demise shopkeepers.
8. **Blood Point (`bp`) drain/refill** messages (`feed`, `drain`, blood potions) and **corpse retrieval** messages (`get all corpse`, `sac corpse`).
