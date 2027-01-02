# AI Shared Repository Access and File Index
**Effective date:** 2027-01-01
**Project:** Squishums / Dawn of Demise autonomous player
**Canonical coordination record:** [SQUISHUMS_MASTER_COORDINATION.md](SQUISHUMS_MASTER_COORDINATION.md)
**Authority:** Project director (user). This file defines required discovery, access verification, and cross-agent handoff. It does not itself grant GitHub permissions or make private repositories visible.
## 1. Required repositories
All agents must treat these three repositories as in-scope project resources and must inspect the exact current contents relevant to their assigned work, not rely on summaries or stale local copies.
| Repository | Project role | Required use | Access status known to coordinator |
|---|---|---|---|
| `dolphinesquidhunter-star/Squishums` | Primary bot, runtime bridge, code, tests, workflows, project knowledge and coordination | Canonical implementation and integration target; inspect target branch/commit for every code claim | ChatGPT GitHub integration has access |
| `dolphinesquidhunter-star/Carto` | Cartobot reference implementation | Compare behavior and source against Squishums; use current authoritative Cartobot source only | ChatGPT GitHub integration previously returned 404/not found; access not confirmed |
| `dolphinesquidhunter-star/Squishums-private-data` | Private operational data, including `dod_master.db` via Git LFS | Inspect relevant data/schema/manifests when authorized; preserve private-data boundaries and never publish credentials or sensitive records | ChatGPT GitHub integration previously returned 404/not found; access not confirmed |
**Important:** a 404/not-found response from an integration is an access limitation, not proof that a repository does not exist. Do not replace either repository with guesses, stale copies, or an empty-data assumption.
A separate MUD connection/runtime repository has also been mentioned by the project director, but its exact GitHub identity is not verified. Do not guess its name, clone a similarly named repository, or modify it. Record its verified URL and role here once identified.
## 2. Agent access and review matrix
Never mark access as confirmed merely because an agent knows the repository name or has read a summary. Each agent must report the exact repo URL, access method, branch/ref, commit SHA, and whether it could enumerate and read the required files.
| Agent/system | Squishums | Carto | Squishums-private-data | Last verified evidence |
|---|---|---|---|---|
| ChatGPT | Integration access available; verify ref per task | Not confirmed (previous 404) | Not confirmed (previous 404; LFS access also unverified) | Coordinator must record exact commit/ref for each inspection |
| Claude | Not independently confirmed | Not independently confirmed | Not independently confirmed | Require Claude to provide access proof and inventory |
| Hydrogen | Not independently confirmed | Not independently confirmed | Not independently confirmed | Require Hydrogen to provide access proof and inventory |
| GitHub Actions | Workflow-scoped; repository checkout/token permissions only | Not automatic | Not automatic; LFS/token permissions must be configured | Verify workflow permissions and checkout steps per workflow |
| Other agents/tools | Unknown until tested | Unknown until tested | Unknown until tested | Must complete the same verification protocol |
Status values: `CONFIRMED-READ`, `CONFIRMED-PARTIAL`, `NO-ACCESS`, `NOT-TESTED`, `BLOCKED-LFS`. Add date and exact evidence; do not infer.
## 3. Mandatory session-start protocol for every AI
1. Read this file and `SQUISHUMS_MASTER_COORDINATION.md`.
2. Read `AI_RESPONSIBILITIES_AND_CHATGPT_NEXT_STEPS.md` and the mandatory `project_knowledge/DOD_GAME_KNOWLEDGE_LEDGER.md` before gameplay-related work.
3. Resolve the assigned task's exact target branch and commit. Record the SHA; never assume `main` is the target if a task specifies a PR branch.
4. Verify access to all three required repositories. Enumerate the repository tree and identify submodules, Git LFS objects, archives, generated artifacts, and ignored/private data that affect the task. Record any inaccessible paths explicitly.
5. Search the full relevant file set, not just README files or a curated subset. For source comparisons, identify the exact authoritative Carto version/archive and hash.
6. Report the paths inspected, paths not inspected, exclusions, file hashes/blob SHAs where practical, and the reason for each exclusion.
7. Before making a claim that a feature exists, is missing, or is fixed, cite the exact repository, ref/SHA, path and line/function or data record. For tests, include exact command, environment, result and artifacts.
8. Before editing, check the ownership matrix and current work assignments. Do not overlap another agent's write scope. Use a dedicated branch and isolated workspace/DB.
9. Submit findings as a separate dated report or PR. A second agent must cross-review material findings; the author cannot self-certify.
10. Update the access matrix only with evidence. If blocked, request the project director to grant the required repository/team permissions or provide a secure approved access method. Never copy private credentials into this document.
## 4. Canonical information map
The following is the expected source map. Agents must verify paths against the current repository tree and report any moved/renamed/missing paths.
### Squishums
- `dod_bot_pkg/`: Python bot logic; inspect all relevant modules and callers, not isolated snippets.
- `mudlet/dod_bot_bridge.lua`: Mudlet-side bridge; related to but not proof of identity of the separate runtime repository.
- `tests/`: regression and unit coverage; identify tests that actually exercise the target behavior.
- `project_knowledge/DOD_GAME_KNOWLEDGE_LEDGER.md`: mandatory game-mechanics source-of-truth ledger.
- `project_knowledge/KNOWLEDGE_INTEGRATION_LEDGER.md`: knowledge-to-runtime integration traceability.
- `docs/coordination/`: master record, agent charter, daily progress, audits, reports, task assignments and review records.
- `.github/workflows/` and `scripts/`: CI and explicitly gated live-test workflows; read before any workflow-related task. Never trigger live workflows without explicit authorization.
- Cartobot source archive/related importer: current authoritative source is Cartobot (3), not older Cartobot copies. At the time of this record, Squishums PR #68 proposes replacing legacy sources with `cartobot-src (3).zip`; verify current PR status and exact blob/hash before use.
- Private/runtime data may be absent from the normal source checkout. Do not conclude a table, file or runtime state is empty until checking the authorized private-data source and its exact version.
### Carto
- Treat `dolphinesquidhunter-star/Carto` as the primary reference repository for Cartobot behavior. Inspect its complete relevant tree and identify the current authoritative source/archive by commit and hash.
- Do not substitute older Cartobot snapshots or an extracted folder of unknown provenance for the current authoritative source.
- Use it as behavioral reference only; Squishums remains the implementation target.
### Squishums-private-data
- Treat this as the private operational-data repository. Verify Git LFS pointers and retrieve the actual object only through an authorized LFS-capable checkout/tool.
- Record database file hash, schema/version, commit, LFS object identity, and integrity checks before analysis.
- `dod_master.db` is the authoritative operational DB. Do not create a competing canonical database, overwrite it, or write to production during audit.
- Keep secrets, credentials, personal data, and private raw records out of public reports. Share schema, sanitized evidence, hashes and minimal necessary excerpts instead.
## 5. Project-wide facts every agent must preserve
- Objective: make the existing Squishums bot autonomously progress from legitimate Level 1 through Level 100, complete remort under actual server rules, then reach Class 2 Level 100, with authoritative server proof.
- Current Cartobot comparator: Cartobot (3) only. Older copies are provenance/history, not authoritative.
- Dragon's Exodus research is future inspiration only; it does not expand current implementation scope or authorize ingestion.
- CommandGate is intended to be the sole live command execution path. Do not bypass it.
- No live game actions, production DB writes, credential changes, unsafe cleanup, workflow activation, or merges without the explicit authorization required by the master record.
- Offline tests, simulations, replays, imports, command dispatch and agent reports do not prove live progression.
- Keep user-confirmed mechanics and all evidence labels in the game-knowledge ledger. Do not replace DoD help/SLIST rules with generic MUD assumptions.
- Current high-priority safety incident: LIVE-025 / GitHub Issue #86, arising from a live Testi run that gained +257 XP and one kill on the bot's own counter, remained Level 2, reached 0 HP, and received the server's repeated-command spam warning. This is a real reported live incident. Source-path leads are not a proven complete root cause; Claude's independent audit and Hydrogen's separate implementation must remain non-overlapping.
- PR #67 requires independent review against PR #66 and current main; the user reports #67 omits 28 newer commits from #66 and that the user authored most of #67. Do not close or merge either as superseded without independent comparison and authorization.
- No canonical T-01..T-32 task register file has been found in the inspected repository sources so far. Preserve those labels as coordination IDs unless a canonical register is located; do not fabricate one.
- The three repositories are project resources, but access to each is agent-specific and must be proven. Do not tell the user "all agents have all files" until the matrix is populated with evidence.
## 6. Current coordination work and safety handoff
- Claude's next independent task: `COORD-003 — Independent LIVE-025 Safety Audit`, including complete command/queue/HP/death/spam failure-path reconstruction, low-HP escape edge cases, outbound burst controls, test matrix, independent PR #67 review, and T-01..T-32 register search.
- Restrictions on that audit: read-only; no commits, pushes, merges, PR closures, workflow changes, live connections/game commands, production DB writes, or cleanup of temporary test copies.
- Hydrogen is the implementation engineer, but must not overlap Claude's read-only audit. Implementation begins only after findings are reconciled and assigned; all fixes require regression tests and independent review.
- Current known CI checkpoint: main workflow run `53115736193` had TypeScript passed while Python was still in progress at the last recorded poll. Refresh before claiming final status.
- PR #82 CI workflow is merged to main at `fa24677f70c934ede110be7f32b473618bdb5490`; it is offline CI only and does not authorize live testing.
- PR #85 autonomous Codex repair workflow remains draft; do not enable/merge recurring code-writing automation without explicit approval and independent validation.
- PR #10 final DB verification guard is not in main and remains divergent; do not merge wholesale.
- PR #68 Cartobot (3) consolidation is open pending exact-head focused tests and independent review; refresh status before relying on it.
- PRs #69 and #84 have proposed fixes for AUD-009 and AUD-001 respectively; inspect exact heads and test evidence before acceptance.
## 7. Required agent handoff template
Every agent response or committed report must include:
- `Agent / report ID / date`
- `Repositories accessed`: full URLs, access result, refs and commit SHAs
- `File inventory`: total files enumerated, relevant files read, paths skipped, LFS/submodule/archive handling
- `Scope`: systems, features, branches and explicit exclusions
- `Findings`: stable IDs, severity, evidence class, exact paths/lines/data records
- `Tests`: commands, environment, counts, pass/fail, logs/artifacts
- `Cross-review`: reviewer, disposition (AGREE / DISAGREE / PARTIAL), evidence and unresolved points
- `Handoff`: implementation owner, no-overlap confirmation, acceptance criteria and next blocker
## 8. Access remediation and publication rules
A shared Markdown file is a coordination index, not a permission grant. For all AIs to read all source information, the project director must ensure each agent's execution environment has authenticated read access to each repository and the required Git LFS objects. For CI, configure narrowly scoped read permissions and explicit checkouts; never use broad write tokens for read-only agents.
- If an agent cannot access a private repository, it must say so and stop claims that depend on that data. The director may grant read-only team access or provide an approved sanitized export.
- Do not make `Squishums-private-data` public merely to simplify sharing.
- Do not duplicate the full private database into the public Squishums repository. Publish only sanitized schema/manifests/approved derived evidence.
- Keep the coordination record and non-sensitive reports in Squishums. Keep sensitive operational data in the private-data repository.
- After a source file changes, agents must refresh from the relevant commit; an old local copy is not "shared current information".
- At the end of each task, update the access matrix and list new/changed source files so other agents can fetch the exact version.
## 9. Change log
- **2027-01-01:** Created the cross-repository access protocol, repository role map, per-agent verification matrix, mandatory session-start procedure, project-wide handoff facts, and private-data safeguards. Initial access statuses are deliberately marked unconfirmed where no evidence exists.


## 4A. Expanded critical-file and evidence-location register (mandatory discovery map)
**Purpose:** prevent false findings such as “the database is missing,” “no source evidence exists,” or “the feature has no tests” when an artifact is stored outside the ordinary tracked source tree, in Git LFS, in the Library, in a runtime working directory, or under a different subsystem. This is a discovery index, not a claim that every listed artifact is present in every agent's checkout. Verify each location and exact version before use; if inaccessible, report ACCESS-BLOCKED / NOT-LOCATED rather than MISSING.
### A. Primary runtime and decision path — Squishums
| Path | Why it matters / inspect when |
|---|---|
| `dod_bot_pkg/brain.py` | Main incoming-text/event processing, death handling, state synchronization, bot stop/restart integration; inspect for parser-to-runtime event flow. |
| `dod_bot_pkg/orchestrator.py` | Task dispatch, priorities, lifecycle, corpse-recovery dispatch, progression and cross-manager orchestration. |
| `dod_bot_pkg/planner.py` | Priority selection and task decisions; trace database facts into actual action selection. |
| `dod_bot_pkg/command_gate.py` | Command authorization, cooldowns, safety checks and command execution boundary. Intended sole live-command path. |
| `dod_bot_pkg/combat.py` | Combat state, attacker/enemy tracking, combat events, death detection and corpse timer initiation. |
| `dod_bot_pkg/survival.py` | HP/resource survival, hunger/thirst, death timer, corpse route/supplication, recovery and emergency decisions. |
| `dod_bot_pkg/parser.py` | Stream/event, room, mob, prompt, death, combat, item and response parsing. |
| `dod_bot_pkg/mapper.py` | Room identity, room looks, exits, mob sightings, world graph and route/navigation evidence. |
| `dod_bot_pkg/db.py` | SQLite schema, migrations, persistence, table accessors, knowledge and runtime records. Read before asserting a table/field is absent. |
| `dod_bot_pkg/catalogue.py` | Mob/item/room/shop catalogue retrieval and identity normalization. |
| `dod_bot_pkg/equipment.py` | Equipment selection, item handling, corpse multipass loot helper, inventory/carry constraints and gear recovery. |
| `dod_bot_pkg/skills.py` | Skill/spell knowledge, SLIST/practice parsing and ability eligibility. |
| `dod_bot_pkg/quests.py`, `dod_bot_pkg/quest_catalog.py` | Quest records, stages, quest-giver and objective logic. |
| `dod_bot_pkg/supplies.py` | Shops, purchase/sale confirmation, consumables and supply acquisition. |
| `dod_bot_pkg/integration.py` | Event wiring among brain, managers and supervisor; death/recovery integration. |
| `dod_bot_pkg/config.py` | Runtime configuration, DB selection and local-runtime enforcement; check before assuming default paths. |
| `dod_bot_pkg/self_improver.py`, `dod_bot_pkg/supervisor.py`, `dod_bot_pkg/dev_research.py` | Self-improvement/research/supervision and recovery state; inspect when lifecycle or agent-control behavior is in scope. |
| `dod_bot_pkg/area_readiness.py`, `dod_bot_pkg/world_intel.py`, `dod_bot_pkg/knowledge.py` (if present at target ref) | Area/mob safety, world intelligence, knowledge retrieval; verify exact filenames at target ref before citing. |
| `mudlet/dod_bot_bridge.lua` | Mudlet-side bridge and transport integration. A separate runtime repository has been mentioned but its identity is not yet verified; this file is not proof that the separate repo is present. |
| `server.ts`, `serverOps.ts`, `src/`, `public/assets/aistudio/` (where present) | Web/server/UI integration and operational endpoints; include in audits touching browser/server, bridge, dashboards or control surfaces. Verify current tree. |
### B. Database, schemas, manifests and generated runtime state
**Critical rule: `dod_master.db` is a known project database and must never be declared missing merely because it is not tracked in the public Squishums Git tree or was not found in the current checkout.** It is the authoritative operational/knowledge SQLite database referenced by project records. It may be held in `dolphinesquidhunter-star/Squishums-private-data` (including Git LFS), mounted in a local runtime/workspace, or supplied as an authorized snapshot. Its exact private-repository path and current object/hash must be resolved from the private-data repository or the director's approved runtime environment; do not guess the path.
| Artifact / location | What it contains / required handling |
|---|---|
| `dod_master.db` | Authoritative SQLite database; check private-data repository, Git LFS pointers/objects, approved local runtime/workspace mounts and configuration-selected DB path. Never create a substitute and call it canonical; never overwrite production. |
| `dod_bot_pkg/db.py` | Canonical schema and access layer; inspect table creation, migrations, indexes, KV records and data access methods. |
| `scripts/build_master_db.py` | Builds/rebuilds the standalone populated knowledge DB from approved source inputs; inspect before any rebuild. |
| `dod_master.db-wal`, `dod_master.db-shm`, backups/snapshots, scratch DBs | Possible SQLite sidecars/backups/isolated test copies. Preserve consistent DB + WAL/SHM handling; distinguish production from scratch copies by path, hash, configuration and provenance. |
| `dod_profiles.json`, `dod_local_credentials.json` | Known runtime/profile and credential filenames from prior environment notes. May be local/ignored/not present in Git. Never publish credentials; verify actual location securely. |
| `dod_bot_pkg/config.py`, environment variables, launchers and runtime entrypoints | Determine which DB/profile/credential/bridge path is actually selected; do not assume repository root is runtime working directory. |
| `squishums-repository-ingestion-ci.json` | Knowledge ingestion manifest/source coverage accounting; inspect before calling help/SLIST ingestion incomplete. |
| SQLite tables (inspect schema rather than assume names): | Knowledge/world: `help_topics`, `skills`, `areas`, `rooms`, `room_exits`, `mobs`, `items`, `item_stats`, `mob_drops`, `shops`, `shop_items`, `quests`, `deities`, `race_class_allowed`, `alignment_rules`, `secret_discoveries`; runtime/telemetry: `character_state`, `bot_kv`, `raw_logs`, `unknown_lines`, `command_log`, `combat_logs`, `deaths`, `kill_history`, `room_spawns`, `quest_announcements`, `corpse_recovery_log`/equivalent recovery records, and other tables actually present at the DB schema version. Table names are a discovery list, not a guarantee every version contains every table. |
| `dod_bot_pkg/db.py` table declarations and DB introspection output | Authoritative for the exact schema of the inspected DB version; report `sqlite_master` table list, schema version, quick_check, FK check, file size and SHA-256 when authorized. |
**Do not equate an empty runtime table with an absent database or absent knowledge.** The knowledge database may be populated while live-session tables such as current rooms, command logs or deaths remain empty. Conversely, a populated schema does not prove runtime retrieval or live gameplay.
### C. Game-mechanics evidence and source corpora
These are important evidence artifacts and may exist in the repository, the user's ChatGPT Library/conversation attachments, a private repository, or a local working directory. Search all authorized surfaces before reporting them missing.
| Artifact / known name | Coverage / use |
|---|---|
| `project_knowledge/DOD_GAME_KNOWLEDGE_LEDGER.md` | Mandatory normalized mechanics/evidence ledger; contains source register, evidence classes, mechanics and stable IDs. |
| `project_knowledge/GAME_MECHANICS.md` | Mechanics notes; consult original cited evidence before relying on summaries. |
| `project_knowledge/KNOWLEDGE_INTEGRATION_LEDGER.md` | Source → ingestion → DB → retrieval → decision → command → outcome traceability. |
| `project_knowledge/GAMEPLAY_LOG_FINDINGS.md` | Findings extracted from historical game logs. |
| `project_knowledge/UNRESOLVED_QUESTIONS.md` | Open mechanics/evidence questions. |
| `project_knowledge/MASTER_PROJECT_REQUIREMENTS.md` | Scope and north-star requirements. |
| `project_knowledge/CARTOBOT_INTEGRATION_NOTES.md` | Cartobot behavioral comparison and integration notes. |
| `project_knowledge/VERIFICATION_STATUS.md` | Verification and evidence status. |
| `egg.txt`, Library capture `egg (1).txt` | Large 822-request help sweep; the sweep includes duplicates, refused/immortal-only/unresolved requests and unparsed segments. It is not 822 unique successful help bodies. |
| `GPTR.txt` | Focused help output including HELP SKILLS, SLIST and PRACTICE. |
| `GPTR2.txt` | Historical Cleric SLIST/practice output through Level 100; character/context-specific. |
| `2026-12-20#23-05-18.txt` | Historical 13-class SLIST capture; manifest reports 1,394 skill rows. Separate from the 822-topic help sweep. |
| `kzi.txt`, `LL.txt`, `2026-12-05#19-35-30.txt` | Historical gameplay transcripts with recall, corpse, death, survival, room identity, combat, practice and other runtime observations. Historical logs are not current live state. |
| `GPT3.txt`, `GPTR.txt`, `GPTR2.txt`, `2026-12-20#23-05-18.txt`, `2026-12-05#19-35-30.txt` | Additional user-provided source captures referenced in earlier audit inventories; inspect provenance and avoid treating duplicate/older versions as current. |
| `cartobot-src (3).zip` and extracted `cartobot/` | Current Cartobot (3) reference source and embedded historical copy. Use only the exact authoritative archive/commit/hash identified in the knowledge ledger; do not substitute older Cartobot copies. |
| `kzi.txt`, `LL.txt`, `egg.txt`, `*.txt` source captures | If absent from GitHub, search the approved Library and current conversation attachments before classifying as missing. Do not upload private/raw logs to public repo without approval. |
### D. Tests and reproducibility
| Path | Why it matters |
|---|---|
| `tests/` | Full test tree; enumerate all tests for the affected subsystem and cross-module tests. |
| `tests/test_brain.py` | Brain event flow, death detection, kill-switch and integration paths. |
| `tests/test_survival.py` | Survival, corpse timer, corpse recovery and supplication behavior. |
| `tests/test_command_gate.py` | CommandGate, command safety, cooldown and anti-spam behavior. |
| `tests/test_combat.py` | Combat event tracking, attackers/enemies, death and combat outcomes (verify exact current path). |
| `tests/test_mapper.py`, `tests/test_parser.py`, `tests/test_orchestrator.py`, `tests/test_planner.py` (where present) | Room/mob parsing, graph/navigation, task selection and lifecycle integration; verify filenames at target ref. |
| `tests/test_local_runtime_enforcement.py` | Local populated DB/runtime enforcement checks. |
| `tests/test_quest_broadcast_and_turnin.py` | Quest broadcast/turn-in lifecycle. |
| `tests/` TypeScript/server tests and root `package.json` / lockfiles (where present) | Browser/server/bridge integration and build/test scripts. |
| `scripts/` | DB build, validation, import, audit and operational scripts; enumerate before concluding no validator/importer exists. |
| `.github/workflows/` | CI and map-capture workflows; inspect all workflow files and triggers. Live workflows on non-main branches/PRs must also be searched separately. |
### E. Coordination and durable audit records
- `docs/coordination/SQUISHUMS_MASTER_COORDINATION.md` — master decisions, status, active focus, safety gates and cross-agent history.
- `docs/coordination/AI_TASK_QUEUE_AND_ASSIGNMENTS_2027-01-01.md` — numbered task ownership, dependencies, gates and handoff.
- `docs/coordination/AI_RESPONSIBILITIES_AND_CHATGPT_NEXT_STEPS.md` — role charter and responsibilities.
- `docs/coordination/AI_SHARED_REPOSITORY_ACCESS_AND_FILE_INDEX.md` — this access/file-discovery index.
- `docs/coordination/COORD-003_LIVE-025_SAFETY_AUDIT_AND_WORKFLOW_STATUS_2027-01-01.md` — P0 safety defects, repair gates and workflow status.
- `docs/coordination/RECOVERY-001_DEATH_FAVOR_CORPSE_AND_LIVE_TEST_GATES_2027-01-01.md` — death/favor/corpse source trace and live-test gates.
- `docs/coordination/HYDROGEN_MECHANICS_AND_KNOWLEDGE_INTEGRITY_AUDIT.md` — mechanics audit assignment/specification; verify delivery status separately.
- `docs/coordination/CHATGPT_INDEPENDENT_CODE_AUDIT_2027-01-01.md`, `CHATGPT_WORK_REPORT_AND_QUANTIFIED_ROADMAP_2027-01-01.md`, `DAILY_PROGRESS_AND_NEXT_PRIORITIES_2027-01-01.md` — prior audit/work/progress evidence; inspect when relevant.
- Also inspect all other current files in `docs/coordination/`; this list is not permission to ignore new reports.
### F. Repository and runtime discovery order — mandatory before “missing” findings
1. Enumerate the full tree of the exact repo/ref (including hidden files, submodules and Git LFS pointers where the tool permits); record branch and commit SHA.
2. Inspect the repo's DB/config/build scripts to identify configured DB paths and artifact generation.
3. Search the private-data repository and verify LFS object availability for `dod_master.db`; if integration access returns 404, record access-blocked and ask for approved access rather than declaring absent.
4. Inspect approved runtime/workspace mounts and ignored-file manifests for `dod_master.db`, WAL/SHM, profiles, logs and credentials. Do not print secrets.
5. Search the ChatGPT Library and current conversation attachments for named help/log/archive evidence if not in GitHub. The Library is a distinct evidence surface, not part of the Git tree.
6. Search all relevant source files and tests by symbol/function/table name, not just filenames. Read callers and callees.
7. Report each artifact as one of: `FOUND-AND-INSPECTED`, `FOUND-NOT-INSPECTED`, `ACCESS-BLOCKED`, `NOT-LOCATED-AFTER-DEFINED-SEARCH`, or `NOT-APPLICABLE-WITH-REASON`. Never use `MISSING` without stating which repositories, refs, LFS stores, Library surfaces and runtime paths were actually searched.
8. For every important artifact, include exact repository/path or storage surface, ref/commit/hash/version, access result, and whether contents were actually inspected. A filename in this index is a lead, not proof the current artifact is available.
