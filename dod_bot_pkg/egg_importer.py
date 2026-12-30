"""Authoritative ``egg.txt`` Parser & Idempotent Knowledge Importer (Python 3.10+ stdlib only).

Separates ``egg.txt`` cleanly into:
1. Pre-``SWEEPSTART`` live runtime diagnostic log (lines 1..1221):
   - Extracts empirical parser/mapper/survival diagnostics (e.g., ``#1715``/``#1716``
     room-title bleed/bounce collisions, unscoped help-box ``unknown_format`` leaks,
     and ``#botstop`` / ``PLAYER KILLED`` halt telemetry) into ``knowledge_claims``
     with ``source_table='egg_runtime_log'``.
   - NEVER pollutes ``help_topics`` or ``hlist_manifest`` with runtime log lines.
2. Post-``SWEEPSTART`` Mudlet ``[HELP SWEEPER]`` session:
   - Parses the full ``hlist 0 100`` index (unwrapping mid-word quoted wraps).
   - Parses all sequential ``help "<TOPIC>"`` blocks (822 topics in ``egg.txt``),
     archiving verbatim entries in ``help_topics``, ``help_entry_archive``, and
     ``hlist_manifest`` (marking captured vs ``refused`` for ``No help on that word.``).
   - Unboxes SMAUG twin-panel spell boxes and Chronicles parchment scrolls so both
     ``KnowledgeManager`` and ``WorldIntelligenceEngine`` extract full syntax,
     class/level restrictions, costs, areas, quests, dualclass/remort rules, and
     embedded ASCII maps cleanly.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.knowledge import (
    KnowledgeManager,
    build_claim_identity,
    normalize_conditions,
    normalize_subject,
    sha256_text,
)
from dod_bot_pkg.parser import (
    extract_keywords,
    normalize_boxed_help_text,
    parse_hlist_block,
    strip_ansi,
)

EGG_IMPORTER_VERSION = "egg_importer_v1.1"

DEFAULT_EGG_PATH = Path(__file__).resolve().parent.parent / "egg.txt"

_SWEEPER_START_RE = re.compile(
    r"^(?:Log session starting at .+|SWEEPSTART|\[HELP SWEEPER\].*Requesting HLIST)",
    re.IGNORECASE,
)
_HLIST_START_RE = re.compile(r"^Help Topics in level range\s+\d+\s+to\s+\d+:", re.IGNORECASE)
_HLIST_END_RE = re.compile(r"^(\d+)\s+pages?\s+found\.", re.IGNORECASE)
_SWEEPER_REQ_RE = re.compile(
    r"^\[HELP SWEEPER\](?:</[a-z]+>)?\s*Requesting\s+(\d+)/(\d+):\s+(.+?)\s*\|\s*Next request",
    re.IGNORECASE,
)
_SWEEPER_DONE_RE = re.compile(
    r"^\[HELP SWEEPER\](?:</[a-z]+>)?\s*ALL\s+(\d+)\s+HELP FILES COMPLETED",
    re.IGNORECASE,
)
_SWEEPER_CMD_RE = re.compile(r'^help\s+"?(.+?)"?\s*$', re.IGNORECASE)
_PROMPT_LINE_RE = re.compile(
    r"^(?:\[BOT\||<BOTF\||\[-\d+/\d+hp\s+|<\s*Type\s+HELP\s+START\s*>)",
    re.IGNORECASE,
)
_LOG_VNUM_TITLE_RE = re.compile(
    r"Vnum\s+#(\d+)\s+title\s+changed\s+from\s+'([^']+)'\s+to\s+'([^']+)'",
    re.IGNORECASE,
)
_LOG_UNKNOWN_LEARN_RE = re.compile(
    r"\[LEARN\]\s+new\s+unknown_format\s+\(distinct=(\d+)\):\s*(.+)$",
    re.IGNORECASE,
)


def resolve_egg_path(egg_path: Optional[str | Path] = None) -> Path:
    if egg_path is not None:
        return Path(egg_path)
    if DEFAULT_EGG_PATH.exists():
        return DEFAULT_EGG_PATH
    alt = Path("egg.txt")
    if alt.exists():
        return alt
    return DEFAULT_EGG_PATH


def _parse_runtime_log_diagnostics(runtime_lines: list[str]) -> dict[str, Any]:
    """Extract empirical parser/mapper/survival diagnostics from pre-SWEEPSTART lines."""
    vnum_title_bleeds: dict[int, list[dict[str, str]]] = {}
    unknown_box_examples: list[str] = []
    death_events: list[str] = []
    botstop_events: list[str] = []
    distinct_unknown_max = 0

    for ln in runtime_lines:
        plain = strip_ansi(ln).strip()
        if not plain:
            continue
        m_v = _LOG_VNUM_TITLE_RE.search(plain)
        if m_v:
            vnum = int(m_v.group(1))
            vnum_title_bleeds.setdefault(vnum, []).append(
                {"stored": m_v.group(2), "observed": m_v.group(3)}
            )
            continue
        m_u = _LOG_UNKNOWN_LEARN_RE.search(plain)
        if m_u:
            distinct_unknown_max = max(distinct_unknown_max, int(m_u.group(1)))
            sample = m_u.group(2).strip()
            if (
                len(unknown_box_examples) < 8
                and (
                    "| /|" in sample
                    or "||:|" in sample
                    or "chronicles of the DoD" in sample.lower()
                    or "-=" in sample
                )
            ):
                unknown_box_examples.append(sample[:120])
            continue
        if "PLAYER KILLED" in plain:
            death_events.append(plain)
        elif "Orchestrator stopped" in plain or "KILL SWITCH ENGAGED" in plain:
            botstop_events.append(plain)

    return {
        "line_count": len(runtime_lines),
        "vnum_title_bleeds": vnum_title_bleeds,
        "distinct_unknown_max": distinct_unknown_max,
        "unknown_box_examples": unknown_box_examples,
        "death_events": death_events,
        "botstop_events": botstop_events,
    }


def parse_egg_file(egg_text: str) -> dict[str, Any]:
    """Parse ``egg.txt`` into isolated runtime diagnostics, hlist entries, and help blocks."""
    all_lines = str(egg_text or "").splitlines()
    split_idx = len(all_lines)
    for idx, ln in enumerate(all_lines):
        if _SWEEPER_START_RE.match(strip_ansi(ln).strip()):
            split_idx = idx
            break

    runtime_lines = all_lines[:split_idx]
    sweeper_lines = all_lines[split_idx:]
    diagnostics = _parse_runtime_log_diagnostics(runtime_lines)

    # Extract hlist section
    hlist_lines: list[str] = []
    in_hlist = False
    hlist_declared_total: Optional[int] = None
    for ln in sweeper_lines:
        clean = strip_ansi(ln).rstrip()
        st = clean.strip()
        if not in_hlist:
            if _HLIST_START_RE.match(st):
                in_hlist = True
                hlist_lines.append(clean)
            continue
        hlist_lines.append(clean)
        m_end = _HLIST_END_RE.match(st)
        if m_end:
            hlist_declared_total = int(m_end.group(1))
            break

    hlist_range, hlist_entries, hlist_unknown = parse_hlist_block(hlist_lines)
    hlist_by_kw: dict[str, dict[str, Any]] = {}
    for ent in hlist_entries:
        kw = str(ent["primary_keyword"]).strip().upper()
        if kw and kw not in hlist_by_kw:
            hlist_by_kw[kw] = ent

    # Parse all help "<TOPIC>" entries from [HELP SWEEPER] session
    help_entries: list[dict[str, Any]] = []
    seen_topics: dict[str, int] = {}
    current_req_idx: Optional[int] = None
    current_req_total: Optional[int] = None
    current_topic: Optional[str] = None
    current_cmd: Optional[str] = None
    collecting_body = False
    body_buf: list[str] = []
    declared_total_sweeper: Optional[int] = None
    sweeper_request_count = 0
    duplicate_topics: list[str] = []
    duplicate_conflicts: list[dict[str, str]] = []

    def _flush_entry() -> None:
        nonlocal current_req_idx, current_req_total, current_topic, current_cmd, collecting_body, body_buf
        if current_topic is None or not collecting_body:
            current_req_idx = None
            current_req_total = None
            current_topic = None
            current_cmd = None
            collecting_body = False
            body_buf = []
            return
        # Trim leading/trailing pure whitespace lines while keeping inner ASCII formatting intact
        lines_out = [strip_ansi(x).rstrip() for x in body_buf]
        while lines_out and not lines_out[0].strip():
            lines_out.pop(0)
        while lines_out and not lines_out[-1].strip():
            lines_out.pop()
        raw_ansi = "\n".join(body_buf).strip("\n")
        body_plain = "\n".join(lines_out)
        normalized_text = normalize_boxed_help_text(body_plain)
        kw = current_topic.strip().upper()
        low = body_plain.lower()
        if not body_plain.strip() or "no help on that word" in low or "no help on '" in low or 'no help on "' in low:
            status = "refused"
        elif "only immortals" in low or "for immortals only" in low:
            status = "immortal_only"
        else:
            status = "captured"

        hmeta = hlist_by_kw.get(kw) or {}
        entry = {
            "request_index": current_req_idx,
            "request_total": current_req_total,
            "primary_keyword": kw,
            "min_level": int(hmeta.get("min_level") or 0),
            "aliases": list(hmeta.get("aliases") or [kw]),
            "keywords_raw": str(hmeta.get("keywords_raw") or kw),
            "source_command": current_cmd or f'help "{kw}"',
            "body_raw_ansi": raw_ansi,
            "body_plain": body_plain,
            "normalized_text": normalized_text,
            "status": status,
            "body_sha256": sha256_text(body_plain) if body_plain else "",
        }
        if kw in seen_topics:
            prior = help_entries[seen_topics[kw]]
            duplicate_topics.append(kw)
            if prior.get("body_sha256") != entry.get("body_sha256"):
                duplicate_conflicts.append(
                    {
                        "keyword": kw,
                        "prior_body_sha256": str(prior.get("body_sha256") or ""),
                        "duplicate_body_sha256": str(entry.get("body_sha256") or ""),
                    }
                )
            help_entries[seen_topics[kw]] = entry
        else:
            seen_topics[kw] = len(help_entries)
            help_entries.append(entry)

        current_req_idx = None
        current_req_total = None
        current_topic = None
        current_cmd = None
        collecting_body = False
        body_buf = []

    for ln in sweeper_lines:
        clean = strip_ansi(ln).rstrip()
        st = clean.strip()
        m_done = _SWEEPER_DONE_RE.match(st)
        if m_done:
            declared_total_sweeper = int(m_done.group(1))
            _flush_entry()
            continue
        m_req = _SWEEPER_REQ_RE.match(st)
        if m_req:
            _flush_entry()
            sweeper_request_count += 1
            current_req_idx = int(m_req.group(1))
            current_req_total = int(m_req.group(2))
            current_topic = m_req.group(3).strip().upper()
            continue
        if current_topic is not None and not collecting_body:
            m_cmd = _SWEEPER_CMD_RE.match(st)
            if m_cmd:
                current_cmd = st
                collecting_body = True
                body_buf = []
                continue
        if collecting_body:
            if _PROMPT_LINE_RE.match(st) or st.startswith("Log session ending at "):
                _flush_entry()
                continue
            body_buf.append(clean)

    _flush_entry()

    return {
        "runtime_diagnostics": diagnostics,
        "hlist_range": hlist_range,
        "hlist_declared_total": hlist_declared_total,
        "hlist_entries": hlist_entries,
        "hlist_unknown": hlist_unknown,
        "help_entries": help_entries,
        "sweeper_declared_total": declared_total_sweeper,
        "sweeper_request_count": sweeper_request_count,
        "duplicate_topics": duplicate_topics,
        "duplicate_conflicts": duplicate_conflicts,
    }


def _seed_runtime_diagnostics(
    km: KnowledgeManager,
    diagnostics: dict[str, Any],
    *,
    file_hash: str,
    observed_at_utc: float,
) -> dict[str, int]:
    """Record empirical runtime lessons from lines 1..1221 without writing to help_topics."""
    created = 0
    unchanged = 0
    specs: list[dict[str, Any]] = []

    vnum_bleeds = diagnostics.get("vnum_title_bleeds") or {}
    if vnum_bleeds:
        affected_vnums = sorted(int(v) for v in vnum_bleeds.keys())
        sample_pairs = []
        for v in affected_vnums[:4]:
            for item in vnum_bleeds[v][:4]:
                sample_pairs.append(f"#{v}: {item['stored']} -> {item['observed']}")
        txt = (
            f"Live egg.txt log observed vnum title collisions/bleeds across vnums {affected_vnums} "
            f"(examples: {'; '.join(sample_pairs)}); room parser must ignore inventory/emote/utterance lines "
            "and guard bounced vnums before overwriting titles."
        )
        specs.append(
            {
                "subject": "room vnum title bleed #1715 #1716",
                "domain": "navigation",
                "predicate": "live_log_room_title_corruption_guard",
                "source_text": txt,
                "effects": {
                    "affected_vnums": affected_vnums,
                    "examples": vnum_bleeds,
                    "prevent_inventory_title_bleed": True,
                    "prevent_emote_title_bleed": True,
                },
            }
        )

    unknown_examples = diagnostics.get("unknown_box_examples") or []
    distinct_max = int(diagnostics.get("distinct_unknown_max") or 0)
    if unknown_examples or distinct_max > 0:
        txt = (
            f"Live egg.txt log recorded manual/unscoped help boxes leaking into unknown_format "
            f"(up to distinct={distinct_max}), including twin-panel spell boxes and Chronicles parchment scrolls."
        )
        specs.append(
            {
                "subject": "help output unknown_format leak",
                "domain": "command_format",
                "predicate": "help_box_stream_parser_scoping",
                "source_text": txt,
                "effects": {
                    "distinct_unknown_max": distinct_max,
                    "examples": unknown_examples,
                    "requires_passive_help_box_recognition": True,
                },
            }
        )

    if diagnostics.get("death_events") or diagnostics.get("botstop_events"):
        txt = (
            "Live egg.txt log confirmed #botstop kill switch and PLAYER KILLED immediate halt "
            "on Mudlet bridge disconnect/death."
        )
        specs.append(
            {
                "subject": "kill switch and player death halt",
                "domain": "survival",
                "predicate": "empirical_safety_halt_confirmed",
                "source_text": txt,
                "effects": {
                    "death_events": len(diagnostics.get("death_events") or []),
                    "botstop_events": len(diagnostics.get("botstop_events") or []),
                },
            }
        )

    for sp in specs:
        norm_subj = normalize_subject(sp["subject"])
        norm_cond, scalar = normalize_conditions({})
        ckey, slot, asig = build_claim_identity(
            domain=sp["domain"],
            subject=sp["subject"],
            predicate=sp["predicate"],
            claim_summary=sp["source_text"],
            conditions=norm_cond,
            effects=sp["effects"],
        )
        claim = km.db.upsert_knowledge_claim(
            claim_key=ckey,
            conflict_slot_key=slot,
            assertion_sig=asig,
            domain=sp["domain"],
            subject=sp["subject"],
            norm_subject=norm_subj,
            predicate=sp["predicate"],
            claim_summary=sp["source_text"],
            source_type="empirical",
            source_table="egg_runtime_log",
            source_topic="egg:runtime_log_diagnostics",
            source_entity=sp["subject"],
            source_text=sp["source_text"],
            source_text_hash=sha256_text(sp["source_text"]),
            source_doc_hash=file_hash,
            parser_version=EGG_IMPORTER_VERSION,
            applicable_class=scalar["applicable_class"],
            applicable_race=scalar["applicable_race"],
            applicable_alignment=scalar["applicable_alignment"],
            applicable_min_level=scalar["applicable_min_level"],
            applicable_max_level=scalar["applicable_max_level"],
            applicable_context=scalar["applicable_context"],
            conditions=norm_cond,
            effects=sp["effects"],
            is_ambiguous=False,
            metadata={"knowledge_origin": "live_observation", "source_file": "egg.txt"},
            observed_at_utc=observed_at_utc,
            supersede_same_topic_revisions=False,
        )
        if claim.get("action") == "created":
            created += 1
        else:
            unchanged += 1

    return {"created": created, "unchanged": unchanged, "total": len(specs)}


def import_egg_knowledge(
    target: KnowledgeManager | BotDatabase,
    *,
    egg_path: Optional[str | Path] = None,
    observed_at_utc: Optional[float] = None,
    run_indexers: bool = True,
    world_intel: Optional[Any] = None,
) -> dict[str, Any]:
    """Parse ``egg.txt`` and idempotently import help index, 822 help entries, and diagnostics."""
    if isinstance(target, KnowledgeManager):
        km = target
    elif isinstance(target, BotDatabase):
        km = KnowledgeManager(target)
    else:
        raise TypeError(f"Expected KnowledgeManager or BotDatabase, got {type(target).__name__}")

    epath = resolve_egg_path(egg_path)
    if not epath.exists():
        raise FileNotFoundError(f"egg.txt not found: {epath}")

    raw_text = epath.read_text(encoding="utf-8", errors="replace")
    file_hash = hashlib.sha256(raw_text.encode("utf-8", errors="replace")).hexdigest()
    now_f = km._now_epoch(observed_at_utc)
    if now_f is None:
        now_f = time.time()

    parsed = parse_egg_file(raw_text)
    hlist_entries = parsed["hlist_entries"]
    help_entries = parsed["help_entries"]
    duplicate_topics = list(parsed.get("duplicate_topics") or [])
    duplicate_conflicts = list(parsed.get("duplicate_conflicts") or [])
    hlist_declared = parsed.get("hlist_declared_total")
    sweeper_declared = parsed.get("sweeper_declared_total")
    sweeper_requests = int(parsed.get("sweeper_request_count") or 0)
    help_unique = len(help_entries)
    valid_help_entries = all(
        str(ent.get("primary_keyword") or "").strip()
        and str(ent.get("body_plain") or "").strip()
        and ent.get("status") in {"captured", "refused", "immortal_only"}
        for ent in help_entries
    )
    coverage_complete = bool(
        hlist_declared is not None
        and int(hlist_declared) == len(hlist_entries)
        and sweeper_declared is not None
        and int(sweeper_declared) == sweeper_requests
        and int(sweeper_declared) == len(hlist_entries)
        and sweeper_requests == help_unique + len(duplicate_topics)
        and len({str(ent.get("primary_keyword") or "").strip().upper() for ent in help_entries}) == help_unique
        and valid_help_entries
        and not duplicate_conflicts
    )
    coverage = {
        "hlist_declared_total": hlist_declared,
        "hlist_entries_parsed": len(hlist_entries),
        "sweeper_declared_total": sweeper_declared,
        "sweeper_requests_parsed": sweeper_requests,
        "help_entries_parsed": help_unique,
        "duplicate_topics": duplicate_topics,
        "duplicate_conflicts": duplicate_conflicts,
    }
    if not coverage_complete:
        return {
            "imported": False,
            "complete": False,
            "reason": "incomplete_egg_capture",
            "egg_path": str(epath),
            "egg_name": epath.name,
            "file_hash": file_hash,
            **coverage,
        }

    diag_stats = _seed_runtime_diagnostics(
        km, parsed["runtime_diagnostics"], file_hash=file_hash, observed_at_utc=now_f
    )

    hlist_imported = 0
    for ent in parsed["hlist_entries"]:
        kw = str(ent["primary_keyword"]).strip().upper()
        if not kw:
            continue
        aliases = [str(a).strip().upper() for a in (ent.get("aliases") or [kw]) if str(a).strip()]
        km.db.upsert_hlist_manifest_entry(
            kw,
            min_level=int(ent.get("min_level") or 0),
            aliases=aliases,
            keywords_raw=str(ent.get("keywords_raw") or kw),
            hlist_level_seen=int(ent.get("min_level") or 0),
            source_command="egg.txt:hlist 0 100",
        )
        km.db.upsert_help_topic(
            primary_keyword=kw,
            min_level=int(ent.get("min_level") or 0),
            aliases=aliases,
            keywords_raw=str(ent.get("keywords_raw") or kw),
            body_raw_ansi=None,
            body_plain=None,
            hlist_level_seen=int(ent.get("min_level") or 0),
        )
        hlist_imported += 1

    captured = 0
    refused = 0
    immortal_only = 0
    for ent in parsed["help_entries"]:
        kw = str(ent["primary_keyword"]).strip().upper()
        if not kw:
            continue
        aliases = [str(a).strip().upper() for a in (ent.get("aliases") or [kw]) if str(a).strip()]
        km.db.upsert_hlist_manifest_entry(
            kw,
            min_level=int(ent.get("min_level") or 0),
            aliases=aliases,
            keywords_raw=str(ent.get("keywords_raw") or kw),
            source_command=str(ent.get("source_command") or f'help "{kw}"'),
        )
        km.db.upsert_help_topic(
            primary_keyword=kw,
            min_level=int(ent.get("min_level") or 0),
            aliases=aliases,
            keywords_raw=str(ent.get("keywords_raw") or kw),
            body_raw_ansi=ent["body_raw_ansi"],
            body_plain=ent["body_plain"],
        )
        st = ent["status"]
        if st == "captured":
            sha = km.db.archive_help_entry_verbatim(
                primary_keyword=kw,
                body_raw_ansi=ent["body_raw_ansi"],
                body_plain=ent["body_plain"],
                source_command=str(ent.get("source_command") or f'help "{kw}"'),
            )
            km.db.update_hlist_manifest_status(kw, "captured", body_sha256=sha)
            km.db.mark_command_help_verified(kw, verified=True, help_keyword=kw)
            captured += 1
        elif st == "immortal_only":
            km.db.update_hlist_manifest_status(
                kw, "immortal_only", last_error="egg_sweeper_immortal_only"
            )
            immortal_only += 1
        else:
            km.db.update_hlist_manifest_status(
                kw, "refused", last_error="egg_sweeper_no_help_on_that_word"
            )
            refused += 1

    km_extract_summary: dict[str, Any] = {}
    wi_index_summary: dict[str, Any] = {}
    if run_indexers:
        km_extract_summary = km.extract_from_all_help_topics(incremental=True)
        wi = world_intel
        if wi is None:
            from dod_bot_pkg.world_intelligence import WorldIntelligenceEngine

            wi = WorldIntelligenceEngine(km.db, wall_clock=km._clock)
        wi_index_summary = wi.index_all_help_topics(incremental=True)

    ledger = {
        "complete": True,
        "importer_version": EGG_IMPORTER_VERSION,
        "egg_path": str(epath),
        "egg_name": epath.name,
        "file_hash": file_hash,
        "imported_at_utc": now_f,
        "hlist_entries": hlist_imported,
        "hlist_entries_parsed": len(parsed["hlist_entries"]),
        "hlist_declared_total": parsed["hlist_declared_total"],
        "sweeper_requests_parsed": parsed["sweeper_request_count"],
        "sweeper_declared_total": parsed["sweeper_declared_total"],
        "help_entries_parsed": len(parsed["help_entries"]),
        "duplicate_topics": list(parsed.get("duplicate_topics") or []),
        "duplicate_conflicts": list(parsed.get("duplicate_conflicts") or []),
        "help_captured": captured,
        "help_refused": refused,
        "help_immortal_only": immortal_only,
        "runtime_diagnostics": diag_stats,
    }
    km.db.set_kv("egg_import_ledger", ledger)

    return {
        **ledger,
        "imported": True,
        "knowledge_extraction": km_extract_summary,
        "world_intelligence_index": wi_index_summary,
    }
