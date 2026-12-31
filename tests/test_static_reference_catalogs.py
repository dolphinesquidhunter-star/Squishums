"""Reference knowledge remains queryable without any database seeding/import pipeline."""
from __future__ import annotations
import tempfile
import unittest
from pathlib import Path
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.ladder import AreaLadderManager
from dod_bot_pkg.quests import DEFAULT_QUEST_PATTERNS, QuestManager
from dod_bot_pkg.quest_catalog import QuestCatalogManager
from dod_bot_pkg.supplies import SEEDED_SUPPLIES, SuppliesManager

class TestStaticReferenceCatalogs(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "references.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_area_and_roaming_references_are_available_without_seeding(self) -> None:
        manager = AreaLadderManager(self.db, object())
        rows = manager._runtime_area_ladder_rows()
        self.assertGreaterEqual(len(rows), 4)
        self.assertIn("Hobgoblin Keep", {r["area"] for r in rows})
        self.assertIn("Tropical Forest", {r["area"] for r in rows})
        self.assertTrue(manager.is_roaming_aggro_mob("a hoard of lemmings"))
        self.assertEqual(self.db.get_area_ladder(), [])
        self.assertEqual(self.db.get_roaming_aggro(), [])

    def test_supply_references_are_available_but_not_executable_until_verified(self) -> None:
        manager = SuppliesManager(self.db, object())
        rows = manager.get_reference_supply_catalog()
        self.assertEqual(len(rows), len(SEEDED_SUPPLIES))
        self.assertTrue(any(r["item_key"] == "scroll_wehesl" for r in rows))
        self.assertTrue(any(r["item_key"] == "scarlet_embrace" for r in rows))
        self.assertTrue(all(not r["executable"] for r in rows))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM consumables").fetchone()[0], 0)


    def test_explicit_builtin_seeders_remain_available(self) -> None:
        ladder = AreaLadderManager(self.db, object(), auto_seed=True)
        self.assertGreaterEqual(len(self.db.get_area_ladder()), 4)
        supplies = SuppliesManager(self.db, object(), auto_seed=True)
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM consumables").fetchone()[0],
            len(SEEDED_SUPPLIES),
        )
        self.assertIsNotNone(ladder)
        self.assertIsNotNone(supplies)

    def test_hobgoblin_gear_sources_remain_advisory_without_database_seeding(self) -> None:
        manager = CatalogueManager(self.db, object(), object())
        rows = manager.get_reference_gear_sources()
        self.assertEqual(len(rows), 6)
        self.assertTrue(any(r["source_name"] == "Gorstal" and r["item_name"] == "a black key" for r in rows))
        self.assertTrue(all(not r["executable"] for r in rows))
        self.assertTrue(all(r["verification_status"] == "not_live_verified" for r in rows))
        self.assertEqual(self.db.get_gear_sources(), [])
        self.assertEqual(
            manager.get_reference_gear_sources("iron helmet")[0]["item_name"],
            "an iron helmet",
        )


    def test_equipment_guidance_can_retrieve_historical_gear_sources_without_executing_them(self) -> None:
        manager = EquipmentManager(self.db, object())
        rows = manager.get_repository_item_sources("iron helmet")
        self.assertTrue(any(r["item_name"] == "an iron helmet" for r in rows))
        self.assertTrue(all(r.get("executable") is False for r in rows))
        self.assertEqual(self.db.get_gear_sources(), [])


    def test_quest_catalog_rating_and_riddle_database_apis_round_trip(self) -> None:
        self.db.upsert_quest_catalog_entry(
            title="The Green Valley Trial",
            keyword="green valley trial",
            story_text="Find the old watchtower in Green Valley.",
            suggested_level=5,
            difficulty="easy",
            quest_points_rating="Low",
            mobiles_rating="Low",
            puzzle_rating=None,
            puzzle_note=None,
            overall_rating="Low",
            equipment_rating=None,
            equipment_note=None,
            raw_text="The Green Valley Trial help entry.",
        )
        rows = self.db.get_quest_catalog()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["keyword"], "green valley trial")
        self.db.update_quest_catalog_links(
            "green valley trial",
            linked_areas=["Green Valley"],
            linked_rooms=[],
            linked_mobs=[],
            needs_review=False,
            review_reason=None,
        )
        self.assertEqual(self.db.get_quest_catalog()[0]["linked_areas_json"], '["Green Valley"]')

        self.db.upsert_rating_scale(
            rating_word="Excellent", numeric_rank=5, category="quest_points"
        )
        self.assertEqual(self.db.get_rating_rank("excellent"), 5)

        riddle = self.db.upsert_riddle(
            text="What has roots nobody sees?",
            normalized_text="what has roots nobody sees",
            answer="a mountain",
            source="test_fixture",
        )
        self.assertEqual(riddle["answer"], "a mountain")
        self.assertEqual(
            self.db.get_riddle("What has roots nobody sees?")["answer"],
            "a mountain",
        )
        self.assertEqual(len(self.db.get_riddles()), 1)

    def test_quest_giver_and_active_quest_database_apis_round_trip(self) -> None:
        room_key = self.db.upsert_room(1716, "Temple Square", "Knat")
        self.db.upsert_quest_giver(
            room_key=room_key,
            mob_name="Knat",
            area="Knat",
            trigger_text="quest request",
            requested_phrase="I seek a quest",
        )
        givers = self.db.get_quest_givers("Knat")
        self.assertEqual(len(givers), 1)
        self.assertEqual(givers[0]["mob_name"], "Knat")
        self.assertEqual(self.db.get_quest_giver_by_room(room_key)["mob_name"], "Knat")
        self.db.mark_quest_giver_used(room_key)
        self.assertTrue(self.db.get_quest_giver_by_room(room_key)["last_used"])

        self.db.mark_room_quest_hub(room_key, False)
        self.assertEqual(self.db.get_quest_hub_rooms(), [])
        self.db.mark_room_quest_hub(room_key, True)
        self.assertEqual(self.db.get_quest_hub_rooms()[0]["room_key"], room_key)

        now = "2026-12-30T00:00:00+00:00"
        self.db.conn.executemany(
            "INSERT INTO quests (name, raw_line, captured_at, status) VALUES (?, ?, ?, ?)",
            [
                ("Pending Quest", "pending fixture", now, "pending"),
                ("Active Quest", "active fixture", now, "in_progress"),
                ("Completed Quest", "completed fixture", now, "completed"),
            ],
        )
        self.db.conn.commit()
        active = self.db.get_active_quests()
        self.assertEqual({q["name"] for q in active}, {"Pending Quest", "Active Quest"})

    def test_existing_quest_catalog_links_remain_maintainable_without_help_importers(self) -> None:
        manager = QuestCatalogManager(self.db)
        self.assertEqual(manager.link_all_catalog_quests(), 0)
        self.assertEqual(self.db.get_quest_catalog(), [])

    def test_default_quest_patterns_are_runtime_fallback_without_db_rows(self) -> None:
        manager = QuestManager(self.db, object(), object())
        result = manager.classify_and_extract_quest("Slay 2 ankhegs in the Tropical Forest")
        self.assertEqual(len(DEFAULT_QUEST_PATTERNS), 7)
        self.assertEqual(result["quest_type"], "kill_n_mobs")
        self.assertEqual(result["entities"]["count"], 2)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM quest_patterns").fetchone()[0], 0)

if __name__ == "__main__":
    unittest.main()
