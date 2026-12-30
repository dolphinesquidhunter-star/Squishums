#!/usr/bin/env python3
"""Classify Mudlet and live log transcripts with strict source directionality.

This tool distinguishes prompt-delimited command echoes (`outbound`,
`unknown_manual_or_bot` unless backed by an independent command trace) from
server output (`inbound`) and local logs/blank lines (`metadata`). Unpaired
inbound lines remain `unpaired_inbound`; nothing invents a player action,
command outcome, or BotBrain goal.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

PROMPT_RE = re.compile(
    r"^(?:\[BOT\|.*\]\s*>|<\d+/\d+.*>\s*\[(?:day|night|dawn|dusk)\])\s*$",
    re.IGNORECASE,
)
SESSION_START_RE = re.compile(r"^Log session starting at ")
SESSION_END_RE = re.compile(r"^Log session ending at ")
APP_LOG_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[,.]\d+ "
    r"\[(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\] "
)
LOCAL_META_RE = re.compile(
    r"^(?:[A-Za-z]:\\.*>python(?:\s|$)|System Message:|\[DoD-Bot\])",
    re.IGNORECASE,
)
COMMAND_RE = re.compile(
    r"^(?:help|hlist|quests?|score|practice|slist|inventory|equipment|look|"
    r"consider|where|exits|who|north|south|east|west|up|down|n|s|e|w|u|d|"
    r"ne|nw|se|sw|rest|sleep|stand|wake|recall|open|unlock|buy|list|train|"
    r"sacrifice|repair|wear|wield|compare|save|quit|exit|report|put|get|drop|"
    r"eat|drink|recite|cast|kill|flee|supplicate|say|emote|withdraw|deposit|"
    r"sell|fill|pour|give|ask|answer|follow|group|assist|push|pull|climb|fly|"
    r"swim|enter|leave|close|lock|knock|mount|dismount|advance|quaff|heal|"
    r"pray|sit|tell)\b(?:\s+.*)?$",
    re.IGNORECASE,
)


def classify_log_text(text: str, source_name: str = "<memory>") -> dict[str, Any]:
    lines = text.splitlines()
    records: list[dict[str, Any]] = []
    pairs: list[dict[str, Any]] = []
    current_pair: dict[str, Any] | None = None
    await_command_echo = False
    next_pair_id = 1

    def close_pair(reason: str) -> None:
        nonlocal current_pair
        if current_pair is None:
            return
        current_pair["completion_reason"] = reason
        if reason == "eof":
            current_pair["status"] = (
                "response_observed_truncated"
                if current_pair["response_line_count"]
                else "truncated_no_response"
            )
        else:
            current_pair["status"] = (
                "paired" if current_pair["response_line_count"] else "no_response"
            )
        pairs.append(current_pair)
        current_pair = None

    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.rstrip("\r")
        common = {"source": source_name, "line_number": line_number, "text": line}
        if not line.strip():
            records.append(
                {
                    **common,
                    "direction": "metadata",
                    "record_type": "blank_separator",
                    "pair_id": current_pair["pair_id"] if current_pair else None,
                }
            )
            continue
        if SESSION_START_RE.match(line):
            close_pair("session_start")
            await_command_echo = True
            records.append(
                {
                    **common,
                    "direction": "metadata",
                    "record_type": "session_start",
                    "pair_id": None,
                }
            )
            continue
        if SESSION_END_RE.match(line):
            close_pair("session_end")
            await_command_echo = False
            records.append(
                {
                    **common,
                    "direction": "metadata",
                    "record_type": "session_end",
                    "pair_id": None,
                }
            )
            continue
        if APP_LOG_RE.match(line) or LOCAL_META_RE.match(line):
            records.append(
                {
                    **common,
                    "direction": "metadata",
                    "record_type": "local_diagnostic",
                    "pair_id": current_pair["pair_id"] if current_pair else None,
                }
            )
            continue
        if PROMPT_RE.match(line):
            close_pair("next_prompt")
            await_command_echo = True
            records.append(
                {
                    **common,
                    "direction": "inbound",
                    "record_type": "server_prompt",
                    "pair_id": None,
                }
            )
            continue
        if await_command_echo and COMMAND_RE.match(line.strip()):
            close_pair("next_command")
            pair_id = f"{source_name}:{next_pair_id}"
            next_pair_id += 1
            current_pair = {
                "pair_id": pair_id,
                "source": source_name,
                "command_line": line_number,
                "command_text": line.strip(),
                "actor_attribution": "unknown_manual_or_bot",
                "response_line_count": 0,
                "response_start_line": None,
                "response_end_line": None,
            }
            records.append(
                {
                    **common,
                    "direction": "outbound",
                    "record_type": "command_echo",
                    "pair_id": pair_id,
                    "actor_attribution": "unknown_manual_or_bot",
                }
            )
            await_command_echo = False
            continue
        if current_pair is not None:
            current_pair["response_line_count"] += 1
            if current_pair["response_start_line"] is None:
                current_pair["response_start_line"] = line_number
            current_pair["response_end_line"] = line_number
            records.append(
                {
                    **common,
                    "direction": "inbound",
                    "record_type": "paired_response",
                    "pair_id": current_pair["pair_id"],
                }
            )
        else:
            records.append(
                {
                    **common,
                    "direction": "inbound",
                    "record_type": "unpaired_inbound",
                    "pair_id": None,
                }
            )
            await_command_echo = False

    close_pair("eof")
    command_count = len(pairs)
    paired_count = sum(1 for pair in pairs if pair["status"] == "paired")
    counts: dict[str, int] = {}
    for record in records:
        key = str(record["record_type"])
        counts[key] = counts.get(key, 0) + 1
    return {
        "source": source_name,
        "line_count": len(lines),
        "records": records,
        "command_response_pairs": pairs,
        "summary": {
            "line_count": len(lines),
            "record_type_counts": counts,
            "command_echoes": command_count,
            "commands_with_response_before_next_prompt": paired_count,
            "commands_without_response_or_truncated": command_count - paired_count,
            "pairing_coverage_percent": round(paired_count / command_count * 100.0, 2)
            if command_count
            else None,
            "unpaired_inbound_lines": counts.get("unpaired_inbound", 0),
            "actor_attribution": "unknown for command echoes; no command is claimed as BotBrain-issued without an independent command trace",
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="JSONL file with one classified source line per record",
    )
    parser.add_argument(
        "--summary",
        type=Path,
        required=True,
        help="JSON summary and command/response pairs",
    )
    args = parser.parse_args()
    text = args.source.read_text(encoding="utf-8", errors="replace")
    result = classify_log_text(text, str(args.source))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as handle:
        for record in result["records"]:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    summary = {key: value for key, value in result.items() if key != "records"}
    args.summary.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary["summary"], sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
