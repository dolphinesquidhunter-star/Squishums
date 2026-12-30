"""Explicit provenance and runtime-consumer dispositions for parser-unresolved help segments."""
from __future__ import annotations
from collections import Counter
from datetime import datetime, timezone
from typing import Any

DISPOSITIONS = {
    "unparsed_mechanic": (
        "mechanic_reference_pending_structured_extraction",
        "The deterministic parser did not safely normalize this mechanic into a structured claim. The exact source segment remains indexed and retrievable.",
        "structured_extraction_pending",
        0.0,
    ),
    "ambiguous_phrasing": (
        "ambiguous_reference",
        "The source uses hedged or context-dependent wording; do not promote it to a definitive rule without corroboration.",
        "contextual_resolution_pending",
        0.0,
    ),
    "unparsed_text": (
        "raw_text_reference",
        "No safe deterministic claim was extracted. Preserve the verbatim segment as searchable source context rather than inventing a rule.",
        "raw_reference_only",
        0.0,
    ),
    "help_refusal_or_missing": (
        "source_unavailable",
        "The requested help content was refused or absent from the capture; no factual claim can be extracted.",
        "source_unavailable",
        0.0,
    ),
}

def disposition_unparsed_segments(db: Any) -> dict[str, Any]:
    conn = db.conn
    if not db.table_exists("knowledge_unparsed_segments") if hasattr(db, "table_exists") else False:
        return {"total": 0, "dispositioned": 0, "status": "no_unparsed_segments_table"}
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_unparsed_segments'"
    ).fetchone()
    if not exists:
        return {"total": 0, "dispositioned": 0, "status": "no_unparsed_segments_table"}
    conn.executescript("""
      CREATE TABLE IF NOT EXISTS knowledge_segment_dispositions(
        segment_id INTEGER PRIMARY KEY,
        source_table TEXT NOT NULL,source_topic TEXT,source_entity TEXT,segment_index INTEGER,
        source_text TEXT NOT NULL,source_text_hash TEXT NOT NULL,source_doc_hash TEXT,
        parser_reason TEXT NOT NULL,disposition TEXT NOT NULL,disposition_reason TEXT NOT NULL,
        runtime_consumer TEXT NOT NULL,review_status TEXT NOT NULL,
        interpretation_confidence REAL NOT NULL,evidence_class TEXT NOT NULL,
        created_at_utc TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_knowledge_segment_dispositions_topic
        ON knowledge_segment_dispositions(source_topic,disposition);
      CREATE INDEX IF NOT EXISTS idx_knowledge_segment_dispositions_hash
        ON knowledge_segment_dispositions(source_text_hash);
    """)
    rows = conn.execute("SELECT * FROM knowledge_unparsed_segments ORDER BY id").fetchall()
    now = datetime.now(timezone.utc).isoformat()
    counts: Counter[str] = Counter()
    for row in rows:
        reason = str(row["reason"] or "unparsed_text")
        disposition, explanation, review, confidence = DISPOSITIONS.get(
            reason,
            ("raw_text_reference", "No deterministic rule matched; exact source text is preserved for retrieval.",
             "raw_reference_only", 0.0),
        )
        text = str(row["plain_text"] or row["raw_text"] or "")
        conn.execute(
            "INSERT OR REPLACE INTO knowledge_segment_dispositions "
            "(segment_id,source_table,source_topic,source_entity,segment_index,source_text,"
            "source_text_hash,source_doc_hash,parser_reason,disposition,disposition_reason,"
            "runtime_consumer,review_status,interpretation_confidence,evidence_class,created_at_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(row["id"]),str(row["source_table"]),row["source_topic"],row["source_entity"],
             int(row["segment_index"]),text,str(row["text_hash"]),row["source_doc_hash"],reason,
             disposition,explanation,
             "PersistentKnowledgeStore.search_all_knowledge via decision_context.related_evidence",
             review,confidence,"captured_help_segment_raw_reference",now),
        )
        counts[disposition] += 1
    conn.commit()
    total = len(rows)
    dispositioned = int(conn.execute("SELECT COUNT(*) FROM knowledge_segment_dispositions").fetchone()[0])
    return {
        "total": total, "dispositioned": dispositioned,
        "by_disposition": dict(sorted(counts.items())),
        "structured_extraction_pending": counts["mechanic_reference_pending_structured_extraction"],
        "contextual_resolution_pending": counts["ambiguous_reference"],
        "raw_reference_only": counts["raw_text_reference"],
        "source_unavailable": counts["source_unavailable"],
        "runtime_consumer": "PersistentKnowledgeStore.search_all_knowledge via decision_context.related_evidence",
        "status": "PASS" if total == dispositioned else "BLOCKED",
        "evidence_class": "provenance_preserved_not_equivalent_to_structured_claim_extraction",
    }
