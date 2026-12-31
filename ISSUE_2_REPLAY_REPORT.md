# Issue #2 Directional Causal Replay Verification Report

Generated via `scripts/classify_mudlet_log.py` + `dod_bot_pkg/replay_sim.py` (`import_raw_telnet_transcript` -> `ReplayRunner.replay_capture(..., evaluate_planner=True)`).

## Invariants Verified
- **Strict source directionality:** Every transcript line was classified as `inbound` (`server_prompt`, `paired_response`, `unpaired_inbound`), `outbound` (`command_echo`, attributed `unknown_manual_or_bot`), or `metadata` (`session_start`, `session_end`, `local_diagnostic`, `blank_separator`).
- **Causal replay isolation:** Only `inbound` lines drove `BotBrain.on_incoming_line(...)` and `StreamParser` inside isolated sandbox temp DBs (`simulation_isolated=True`). `outbound` echoes and `metadata` diagnostics were never injected as server output.
- **Zero synthetic commands (`commands_issued == 0`):** Replay never fabricates outbound commands, command outcomes, or live MUD socket writes.
- **Live runtime parity:** Live `tdod.org:4000` + Mudlet 5.0.2 execution was **NOT attempted** (offline verification only).

## Per-Transcript Results

| Transcript | Lines | Prompts | Echoes | Paired | Pairing % | Decisions | Unique Decision Tasks | Replay Status | Commands Issued | Defects |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | ---: | ---: |
| `GPT3.txt` | 112 | 2 | 2 | 2 | 100.0% | 2 | travel | PASS | 0 | 0 |
| `GPTR.txt` | 242 | 16 | 15 | 15 | 100.0% | 16 | hunger, travel | PASS | 0 | 0 |
| `GPTR2.txt` | 415 | 12 | 12 | 12 | 100.0% | 12 | training, travel | PASS | 0 | 0 |
| `2026-12-20#23-05-18.txt` | 1672 | 15 | 14 | 14 | 100.0% | 15 | travel | PASS | 0 | 0 |
| `LL.txt` | 2499 | 200 | 80 | 80 | 100.0% | 200 | corpse_recovery, hunger, rest, roaming_retreat, training | PASS | 0 | 0 |
| `kzi.txt` | 672 | 59 | 0 | 0 | N/A (no echoes) | 59 | training, travel | PASS | 0 | 0 |
| `egg.txt` | 17082 | 829 | 0 | 0 | N/A (no echoes) | 829 | corpse_recovery, travel | PASS | 0 | 0 |

## Record Classification & Final Replay State

### `GPT3.txt`
- Record counts: `{"blank_separator": 4, "command_echo": 2, "local_diagnostic": 69, "paired_response": 33, "server_prompt": 2, "session_end": 1, "session_start": 1}`
- Final replayed state: `{"char_name": null, "class_name": null, "hp_cur": 64, "hp_max": 64, "level": 5, "room_title": null, "room_vnum": 1730}`

### `GPTR.txt`
- Record counts: `{"blank_separator": 67, "command_echo": 15, "paired_response": 141, "server_prompt": 16, "session_end": 1, "session_start": 1, "unpaired_inbound": 1}`
- Final replayed state: `{"char_name": null, "class_name": null, "hp_cur": 64, "hp_max": 64, "level": null, "room_title": null, "room_vnum": 1730}`

### `GPTR2.txt`
- Record counts: `{"blank_separator": 34, "command_echo": 12, "paired_response": 355, "server_prompt": 12, "session_end": 1, "session_start": 1}`
- Final replayed state: `{"char_name": "Loriska", "class_name": "Cleric", "hp_cur": 64, "hp_max": 64, "level": 5, "room_title": null, "room_vnum": 1730}`

### `2026-12-20#23-05-18.txt`
- Record counts: `{"blank_separator": 16, "command_echo": 14, "paired_response": 1624, "server_prompt": 15, "session_end": 1, "session_start": 1, "unpaired_inbound": 1}`
- Final replayed state: `{"char_name": null, "class_name": null, "hp_cur": 383, "hp_max": 383, "level": null, "room_title": null, "room_vnum": null}`

### `LL.txt`
- Record counts: `{"blank_separator": 302, "command_echo": 80, "local_diagnostic": 726, "paired_response": 497, "server_prompt": 200, "session_end": 1, "session_start": 1, "unpaired_inbound": 692}`
- Final replayed state: `{"char_name": "Loriska", "class_name": "Cleric", "hp_cur": 52, "hp_max": 52, "level": 5, "room_title": null, "room_vnum": 1730}`

### `kzi.txt`
- Record counts: `{"blank_separator": 113, "local_diagnostic": 92, "server_prompt": 59, "session_end": 1, "session_start": 1, "unpaired_inbound": 406}`
- Final replayed state: `{"char_name": "Loriska", "class_name": "Cleric", "hp_cur": 64, "hp_max": 64, "level": 5, "room_title": null, "room_vnum": 1730}`

### `egg.txt`
- Record counts: `{"blank_separator": 2809, "local_diagnostic": 1223, "server_prompt": 829, "session_end": 1, "session_start": 1, "unpaired_inbound": 12219}`
- Final replayed state: `{"char_name": "IAdmin", "class_name": null, "hp_cur": 64, "hp_max": 64, "level": 5, "room_title": null, "room_vnum": 1730}`
