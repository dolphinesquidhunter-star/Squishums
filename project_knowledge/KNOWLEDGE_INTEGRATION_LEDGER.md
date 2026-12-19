# Knowledge-to-Code-to-Execution Ledger

This is the canonical index connecting source evidence to working behavior. Expand it as every source is processed. Do not mark an item complete merely because it exists in a file, database, or function.

## Status vocabulary
`UNPROCESSED` · `UNDERSTOOD` · `AWAITING_CLARIFICATION` · `REPRESENTED` · `INTEGRATED` · `EXERCISED` · `OFFLINE_VERIFIED` · `LIVE_VERIFIED` · `IRRELEVANT_WITH_REASON` · `CONFLICTING` · `UNSAFE_TO_AUTOMATE`

## Required record fields
| Field | Required content |
|---|---|
| Evidence ID | Stable source identifier |
| Source | Exact filename/source and version/hash |
| Location | Exact line range, record key, or log sequence |
| Context | Character/class/level/room/activity/resources where known |
| Evidence class | Live, help-documented, user-reported, inferred, conflicting |
| Mechanic/behavior | Normalized description |
| Cartobot behavior | Source location and observed logic, or N/A with reason |
| Squishums ingestion | Parser/importer and result |
| Storage | Database table/key/schema or reason not stored |
| Retrieval | Runtime knowledge query/consumer |
| Decision path | Planner/decision function and prerequisites |
| Execution | CommandGate and command path |
| Outcome | Response parser, state delta, and verification |
| Test | Reproducible scenario and result |
| Status | One status from the vocabulary above |
| Gaps/next action | Exact missing link or next verification |

## Initial known issues to reconcile
| Area | Previously observed lead | Required proof |
|---|---|---|
| Slist parsing | Real GPTR2 output may not match parser regex; current/max/MinPos may be lost | Parse real fixture and enforce MinPos/style through actual brain |
| Food priority | Survival logic reportedly tries class food creation before Avatar/shop sources | Brain selects safe nearby food source without unnecessary mana use |
| Consumables | Some selection paths reportedly allow unverified items | Unknown/conflicting/fatal items blocked across all use paths |
| Equipment | Scoring reportedly favors individual items without complete set optimization | Evaluate legal full sets and slot conflicts |
| Character profiles | Prime-stat profiles reportedly disagree across modules | One authoritative profile reconciled with help |
| Currency | 500 versus 1,000 copper per platinum discrepancy | Resolve with authoritative evidence and regression |
| Economy | Sales may be assumed successful without confirming item removal/currency credit | Verify transaction outcome and merchant constraints |
| Runtime integration | Component tests may not establish end-to-end behavior | Evidence-derived scenarios through actual brain path |

Record total source lines/records and processed ranges for each artifact. Track unprocessed, failed-to-parse, duplicate, conflicting, and unresolved material. Include sources judged irrelevant with a reason. Do not fabricate line references or claim full coverage prematurely.
