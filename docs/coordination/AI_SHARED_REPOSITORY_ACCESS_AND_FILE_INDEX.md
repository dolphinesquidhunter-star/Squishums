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
