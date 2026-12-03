# Dawn of Demise Bot — Pre-Flight & Crawler Test Checklist

## Phase A — Offline Unit Verification
- [ ] `python -m unittest discover -s tests -v` passes all parser, DB, and crawler tests.
- [ ] `dod_master.db` initializes cleanly with `help_topics`, `skills`, `rooms`, `exits`, `unknown_lines`, and `raw_logs` tables.

## Phase B — Mudlet 5.0.2 Socket & Kill Switch (`#botstop`)
- [ ] `dod_bot_bridge.lua` loads in Mudlet Scripts with no Lua syntax errors.
- [ ] `#botconnect` connects to `127.0.0.1:4765` while `enabled = false` by default.
- [ ] Incoming MUD prompt lines appear in `raw_logs` with both `raw_ansi` and `plain_text`.
- [ ] Type `#botstatus` and verify `Lines` counter increments as MUD lines arrive.
- [ ] Type `#botstart`, wait for 1–2 commands, then type `#botstop`.
- [ ] Verify Mudlet immediately prints `KILL SWITCH ENGAGED (#botstop). All bot sending HALTED.` and Python logs `KILL SWITCH ENGAGED — all queues cleared.`
- [ ] Confirm zero queued commands execute after `#botstop`.

## Phase C — Autonomous Resumable Crawlers Acceptance
- [ ] Run `#botstart` on a safe room and let the crawler execute `help class`, `slist <class>`, `hlist 0 100`, `help <first keyword>`, race/class helps, `areas`, `deities`, `quests`, `clans`, and `socials`.
- [ ] Verify non-combat commands are spaced by random 0.8–2.5s jitter.
- [ ] Interrupt mid-crawl with `#botstop` after ~10 `help <keyword>` fetches, then type `#botstart` again.
- [ ] Confirm crawling resumes from the exact missing `help_topics` rows (`WHERE body_plain IS NULL`) without duplicating rows.
- [ ] Re-run the crawler after completion and confirm table counts remain identical (idempotent).
- [ ] Spot-check 10 random rows in `help_topics` against live `help <keyword>` output in Mudlet to confirm exact text match.
- [ ] Review `unknown_lines` table and paste any unrecognized output formats (`score`, `help prompt`, `help alignment`, `look`) before enabling combat/navigation modules.

## Phase C2 — Vnum-Based World Mapper Acceptance
- [ ] Walk 100 rooms autonomously with zero desync (prompt `%r` matches expected room key `(vnum, title, area)`).
- [ ] Verify Dijkstra shortest-path routing between any two visited rooms over verified `room_exits`.
- [ ] Verify closed/locked door detection, key unlock attempts, and secret exit logging in `secret_discoveries`.
- [ ] Confirm dangerous rooms (death or heavy HP loss) are flagged `dangerous = 1` and avoided.

## Phase D — Prompt Verification & Survival Guards (Before Autonomous Combat)
- [ ] Capture `score` and `help prompt` output and verify `%r` room vnum matches Room `<#vnum>` in both `prompt` and `fprompt`.
- [ ] Verify Vampire/Demon `bp` token (`%b/%B`) matches `score` before trusting `bp` safety thresholds.
- [ ] Verify `help alignment` and `help align zapping` limits are recorded in `alignment_rules`.
