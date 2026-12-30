import asyncio
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.quests import QuestManager, learn_quest_patterns_from_help
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, t: float = 30000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestQuestLearningPart3(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "quest_learn.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_quest_patterns_built_from_saved_help_topics_with_source_keyword(self) -> None:
        # Save help topics mentioning quest / clerk / reward / assign
        self.db.upsert_help_topic(
            primary_keyword="QUESTS",
            min_level=0,
            aliases=["QUEST", "QUESTS"],
            keywords_raw="QUESTS",
            body_plain="\n".join(
                [
                    "QUESTS",
                    "Syntax: quests | quest info | quest abandon | quest refuse",
                    "Town clerks assign random quests to adventurers.",
                    "Time limit: 30 minutes to finish your assigned task before it expires.",
                    "Abandon rule: You may abandon a quest once every 15 minutes with a small wait.",
                    "Rewards: Completing quests grants xp, quest points (qp), gold, and equipment.",
                    'Example: "Petition: Purge <count> <mob> terrorizing <area>."',
                ]
            ),
        )
        self.db.upsert_help_topic(
            primary_keyword="CLERKS",
            min_level=1,
            aliases=["CLERK", "CLERKS"],
            keywords_raw="CLERKS",
            body_plain="\n".join(
                [
                    "CLERKS",
                    "Clerks wait in town halls and assign tasks when you repeat their greeting.",
                    'Example: "Commission: Recover the <item> stolen by <mob> in <area>."',
                    'Sample: "Dispatch: Track down 4 crystal golems within Arcane Cavern."',
                ]
            ),
        )

        # Clear any builtin/prior quest_patterns to verify pure help-text extraction
        self.db.conn.execute("DELETE FROM quest_patterns")
        self.db.conn.commit()

        summary = learn_quest_patterns_from_help(self.db)
        self.assertEqual(summary["topics_read"], 2)
        self.assertGreaterEqual(summary["patterns_added"], 3)
        self.assertIn("quest abandon", summary["commands"])
        self.assertIn("quest info", summary["commands"])
        self.assertEqual(summary["time_limit_minutes"], 30)
        self.assertTrue(summary["supports_abandon"])
        self.assertTrue(summary["supports_refuse"])
        self.assertIn("qp", summary["reward_types"])
        self.assertIn("gold", summary["reward_types"])
        self.assertIn("equipment", summary["reward_types"])

        rows = self.db.get_quest_patterns(include_unverified=False)
        sources = {r["source_help_keyword"] for r in rows}
        self.assertIn("QUESTS", sources)
        self.assertIn("CLERKS", sources)

        # Verify QuestManager classifies new quests using the help-learned patterns
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv)

        res1 = qm.classify_and_extract_quest("Petition: Purge 6 shadow hounds terrorizing Bleak Moor.")
        self.assertEqual(res1["quest_type"], "kill_n_mobs")
        self.assertEqual(res1["entities"]["count"], 6)
        self.assertEqual(res1["entities"]["mob"], "shadow hounds")
        self.assertEqual(res1["entities"]["area"], "Bleak Moor")

        res2 = qm.classify_and_extract_quest(
            "Commission: Recover the emerald crown stolen by Bone Lich in Cursed Crypt."
        )
        self.assertEqual(res2["quest_type"], "fetch_item")
        self.assertEqual(res2["entities"]["item"], "emerald crown")
        self.assertEqual(res2["entities"]["mob"], "Bone Lich")
        self.assertEqual(res2["entities"]["area"], "Cursed Crypt")

    def test_unmatched_sample_needs_review_and_proposed_pattern_reused_only_after_solving_1_quest(self) -> None:
        self.db.upsert_area("Frozen Cavern", "{30 60} Frozen Cavern", level_range="30-60", rec_min_level=30, rec_max_level=60)
        self.db.upsert_mob("frost goblin", aggro=True)
        self.db.upsert_item("silver chalice", "silver chalice", item_type="treasure")
        rk = self.db.upsert_room(7001, "Clerk Sanctum", "Frozen Cavern")

        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=42,
            hp_cur=400,
            hp_max=400,
            resource_type="m",
            resource_cur=100,
            resource_max=100,
            room_vnum=7001,
            room_title="Clerk Sanctum",
            room_area="Frozen Cavern",
            room_key=rk,
        )

        # Avoid non-deterministic interference with our custom decree wording; seed help & clerk
        self.db.upsert_help_topic("QUESTS", 0, ["QUESTS"], "QUESTS", body_plain="Syntax: quests | say")
        decree_sample_1 = "Bounty decree: cull 3 frost goblin prowling inside Frozen Cavern."
        decree_sample_2 = "Bounty decree: cull 5 ice troll prowling inside Glacial Peak."

        async def transport(cmd: str) -> list[str]:
            if cmd == "say herald":
                return [decree_sample_1]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv)

        # Observe raw clerk room text -> stored in quest_samples
        clerk_lines = [
            "Clerk Sanctum",
            "A quest clerk adjusts spectacles over a ledger.",
            "The quest clerk says, 'State \"herald\" when you are ready for duty.'",
            "[Exits: south]",
        ]
        qm.observe_room_for_clerk(rk, clerk_lines, "Frozen Cavern", room_vnum=7001)

        # Request clerk quest -> receives unmatched assignment decree_sample_1
        acc = asyncio.run(qm.request_clerk_quest(room_key=rk))
        self.assertTrue(acc["accepted"])

        samples = self.db.get_quest_samples()
        self.assertGreaterEqual(len(samples), 2)
        unmatched_assign = next(s for s in samples if s["text"] == decree_sample_1)
        self.assertEqual(unmatched_assign["area"], "Frozen Cavern")
        self.assertEqual(unmatched_assign["level"], 42)
        self.assertEqual(unmatched_assign["outcome"], "assigned")
        self.assertIsNone(unmatched_assign["matched_pattern_id"])
        self.assertEqual(unmatched_assign["needs_review"], 1)
        self.assertIsNotNone(unmatched_assign["proposed_pattern_id"])

        proposed_id = int(unmatched_assign["proposed_pattern_id"])
        pat_row = dict(
            self.db.conn.execute("SELECT * FROM quest_patterns WHERE id = ?", (proposed_id,)).fetchone()
        )
        self.assertEqual(pat_row["status"], "proposed")
        self.assertEqual(pat_row["solved_count"], 0)
        self.assertEqual(pat_row["quest_type"], "kill_n_mobs")

        # BEFORE solving 1 quest: proposed pattern MUST NOT be reused on decree_sample_2
        before_res = qm.classify_and_extract_quest(decree_sample_2)
        self.assertEqual(before_res["quest_type"], "other")
        self.assertIsNone(before_res["pattern_id"])
        self.assertTrue(before_res["needs_review"])

        # Solve 1 quest using that proposed pattern
        promo = qm.mark_sample_quest_solved(decree_sample_1, rewards_text="2500 exp and 6 qp")
        self.assertTrue(promo["updated"])
        self.assertEqual(promo["promoted_pattern_id"], proposed_id)

        pat_after = dict(
            self.db.conn.execute("SELECT * FROM quest_patterns WHERE id = ?", (proposed_id,)).fetchone()
        )
        self.assertEqual(pat_after["solved_count"], 1)

        # AFTER solving >= 1 quest: proposed pattern IS reused on decree_sample_2!
        after_res = qm.classify_and_extract_quest(decree_sample_2)
        self.assertEqual(after_res["quest_type"], "kill_n_mobs")
        self.assertEqual(after_res["pattern_id"], proposed_id)
        self.assertFalse(after_res["needs_review"])
        self.assertEqual(after_res["entities"]["count"], 5)
        self.assertEqual(after_res["entities"]["mob"], "ice troll")
        self.assertEqual(after_res["entities"]["area"], "Glacial Peak")

    def test_quest_report_lists_learned_patterns_unmatched_samples_and_needs_review_quests(self) -> None:
        report_file = Path(self.tmp.name) / "quest_report.txt"
        self.db.upsert_help_topic(
            primary_keyword="QUESTS",
            min_level=0,
            aliases=["QUESTS"],
            keywords_raw="QUESTS",
            body_plain='\n'.join(
                [
                    "QUESTS",
                    "Syntax: quests | quest abandon",
                    'Example: "Royal Writ: Slay <mob> within <area>."',
                ]
            ),
        )
        # Pre-mark crawl checkpoints done except catalog/help learning step
        self.db.save_command_capture("help class", "Warrior", "Warrior")
        self.db.set_crawl_coverage("hlist", "done", max_level_covered=100)
        for cmd in ("areas", "deities", "quests", "clans", "socials"):
            self.db.save_command_capture(cmd, "", "")
        for c in self.db.conn.execute("SELECT class_name FROM class_crawl_status").fetchall():
            self.db.set_class_crawl_status(c["class_name"], "done")

        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        qm = QuestManager(self.db, gate, surv, quest_report_path=str(report_file))

        # Provide the live-captured help evidence that the crawler is expected to learn from.
        self.db.upsert_help_topic(
            primary_keyword="QUESTS",
            min_level=0,
            aliases=["QUEST", "QUESTS"],
            keywords_raw="QUESTS",
            body_plain="\\n".join([
                "QUESTS",
                "Syntax: quests | quest info | quest abandon | quest refuse",
                "Town clerks assign random quests to adventurers.",
                "Rewards: Completing quests grants xp, quest points (qp), gold, and equipment.",
                'Example: "Petition: Purge <count> <mob> terrorizing <area>."',
            ]),
        )
        self.db.upsert_help_topic(
            primary_keyword="CLERKS",
            min_level=1,
            aliases=["CLERK", "CLERKS"],
            keywords_raw="CLERKS",
            body_plain="\\n".join([
                "CLERKS",
                "Clerks wait in town halls and assign tasks when you repeat their greeting.",
                'Example: "Commission: Recover the <item> stolen by <mob> in <area>."',
            ]),
        )

        # Record an unmatched quest sample & an unsolvable needs_review quest
        qm.record_and_learn_from_sample(
            "Strange edict: appease the Silent Spire.",
            area="Astral Plane",
            level=70,
            outcome="assigned",
        )
        self.db.upsert_quest_record(
            "Decipher the Uncharted Seal",
            "Decipher the Uncharted Seal",
            status="needs_review",
            quest_type="other",
            needs_review=True,
            review_reason="unknown_quest_type",
        )

        # Run MasterCrawler (which calls learn_quest_patterns_from_help + writes quest_report.txt)
        crawler = MasterCrawler(
            self.db,
            gate,
            max_hlist_level=100,
            quest_report_path=str(report_file),
        )
        asyncio.run(crawler.run_full_crawl())

        self.assertTrue(report_file.exists())
        text = report_file.read_text(encoding="utf-8")
        self.assertIn("=== Learned Quest Patterns ===", text)
        self.assertIn("source=QUESTS", text)
        self.assertIn("=== Unmatched Quest Samples ===", text)
        self.assertIn("Strange edict: appease the Silent Spire.", text)
        self.assertIn("=== Quests Marked Needs Review ===", text)
        self.assertIn("Decipher the Uncharted Seal", text)
        self.assertIn("unknown_quest_type", text)


if __name__ == "__main__":
    unittest.main()
