"""Tests that every parser-unresolved segment receives an explicit source disposition."""
import unittest
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.unparsed_segment_dispositions import disposition_unparsed_segments

class TestUnparsedSegmentDispositions(unittest.TestCase):
    def test_every_unparsed_segment_is_dispositioned_with_a_runtime_consumer(self):
        db=BotDatabase(":memory:")
        try:
            db.conn.execute("DELETE FROM knowledge_unparsed_segments")
            db.conn.executemany(
              "INSERT INTO knowledge_unparsed_segments "
              "(id,source_table,source_topic,source_entity,segment_index,raw_text,plain_text,text_hash,"
              "source_doc_hash,reason,parser_version,resolved,metadata_json,captured_at_utc,captured_at_iso) "
              "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              [
                (1,'help_topics','A','a',0,'Rest slowly restores movement.','Rest slowly restores movement.','hash1','doc1','unparsed_mechanic','v1',0,'{}',0,'now'),
                (2,'help_topics','B','b',0,'It may be used in battle.','It may be used in battle.','hash2','doc2','ambiguous_phrasing','v1',0,'{}',0,'now'),
                (3,'help_topics','C','c',0,'A distant mountain rises.','A distant mountain rises.','hash3','doc3','unparsed_text','v1',0,'{}',0,'now'),
                (4,'help_topics','D','d',0,'Help was refused.','Help was refused.','hash4','doc4','help_refusal_or_missing','v1',0,'{}',0,'now'),
              ],
            )
            result=disposition_unparsed_segments(db)
            self.assertEqual(result["total"],4)
            self.assertEqual(result["dispositioned"],4)
            self.assertEqual(result["status"],"PASS")
            rows=db.conn.execute("SELECT disposition,runtime_consumer,review_status,source_captured_at FROM knowledge_segment_dispositions ORDER BY segment_id").fetchall()
            self.assertEqual(len(rows),4)
            self.assertTrue(all(row[1] for row in rows))
            self.assertEqual(rows[0][0],"mechanic_reference_pending_structured_extraction")
            self.assertEqual(rows[1][0],"ambiguous_reference")
            self.assertEqual(rows[3][0],"source_unavailable")
            timestamps=[row[3] for row in rows]
            second=disposition_unparsed_segments(db)
            self.assertEqual(second["dispositioned"],4)
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM knowledge_segment_dispositions").fetchone()[0],4)
            self.assertEqual(timestamps,[row[0] for row in db.conn.execute("SELECT source_captured_at FROM knowledge_segment_dispositions ORDER BY segment_id")])
        finally:
            db.close()

if __name__=="__main__": unittest.main(verbosity=2)
