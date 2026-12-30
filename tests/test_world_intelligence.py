"""Automated tests for exhaustive HLIST crawl completeness, verbatim help archival,
15-category structured extraction, embedded ASCII map interpretation, bidirectional
entity relationship graph, command capability catalogue, contradiction tracking,
character-specific recommendations, and active runtime integration across all 8
core bot components.

All tests execute against isolated temporary SQLite databases (never `dod_master.db`)
and clearly use synthetic fixtures — they do NOT represent live MUD acquisition.
"""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.crawler import MasterCrawler
from dod_bot_pkg.db import BotDatabase, WORLD_INTEL_CATEGORIES
from dod_bot_pkg.world_intelligence import WorldIntelligenceEngine


class _FakeGate:
    """Minimal CommandGate stand-in recording commands and returning scripted lines."""

    def __init__(self, responder) -> None:
        self.responder = responder
        self.sent: list[str] = []

    async def send(self, command: str, *, cooldown_key: str = ""):
        self.sent.append(command)
        lines = self.responder(command)
        return SimpleNamespace(lines=lines)


class WorldIntelligenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_dod.db"
        self.now = [1_700_000_000.0]
        self.db = BotDatabase(self.db_path, wall_clock=lambda: self.now[0])
        self.intel = WorldIntelligenceEngine(self.db, wall_clock=lambda: self.now[0])

    def tearDown(self) -> None:
        self.db.conn.close()
        self._tmp.cleanup()

    def _seed_sample_corpus(self) -> None:
        self.db.upsert_command_registry(
            command_name="recall",
            category="movement",
            min_level=0,
            help_keyword="RECALL",
            help_verified=True,
        )
        self.db.upsert_area(
            name="Silverwatch",
            raw_line="Alden | Silverwatch | 12 | 8-15",
            level_range="8-15",
            author="Alden",
            avg_mob_level=12,
            rec_min_level=8,
            rec_max_level=15,
        )
        self.db.upsert_skill("Mage", "spell", 10, "Frostbolt", 85)
        self.db.upsert_skill("Warrior", "skill", 12, "Shieldbash", 80)
        self.db.upsert_skill("Cleric", "spell", 14, "Sanctuary", 90)

        docs: dict[str, tuple[str, str]] = {
            "RECALL": (
                "\x1b[1;36mSyntax: recall [destination]\x1b[0m\nAliases: rec, /\n"
                "Costs 15 movement points.\nRestrictions: Cannot be used while cursed.\n"
                "Recall to your hometown shrine or enter the portal to Silverwatch.\n"
                "See also: PORTAL, MYRLITH",
                "Syntax: recall [destination]\nAliases: rec, /\n"
                "Costs 15 movement points.\nRestrictions: Cannot be used while cursed.\n"
                "Recall to your hometown shrine or enter the portal to Silverwatch.\n"
                "See also: PORTAL, MYRLITH",
            ),
            "WARRIOR": (
                "Warrior is a playable class specializing in melee combat.\n"
                "Primary stat: Strength. Dwarves and Humans excel as Warriors.\n",
                "Warrior is a playable class specializing in melee combat.\n"
                "Primary stat: Strength. Dwarves and Humans excel as Warriors.\n",
            ),
            "DWARF": (
                "Dwarf is a playable race known for toughness.\n"
                "Resistant to poison. Common classes: Warrior, Cleric.\n",
                "Dwarf is a playable race known for toughness.\n"
                "Resistant to poison. Common classes: Warrior, Cleric.\n",
            ),
            "FROSTBOLT": (
                "Syntax: cast 'frostbolt' <target>\nThis spell hurls a shard of ice.\n"
                "Mana cost: 22 mana\nRequires skill: Chill Touch\nMinimum level: 10\n",
                "Syntax: cast 'frostbolt' <target>\nThis spell hurls a shard of ice.\n"
                "Mana cost: 22 mana\nRequires skill: Chill Touch\nMinimum level: 10\n",
            ),
            "SHIELDBASH": (
                "Syntax: shieldbash <target>\nThis skill slams an enemy with your shield.\n"
                "Minimum level: 12. Requires: Bash\n",
                "Syntax: shieldbash <target>\nThis skill slams an enemy with your shield.\n"
                "Minimum level: 12. Requires: Bash\n",
            ),
            "RULES": (
                "Dawn of Demise Rules and Policy.\n"
                "Harassment and illegal multiplaying are prohibited and punishable.\n"
                "Restrictions: Follow pkill rules at all times.\n",
                "Dawn of Demise Rules and Policy.\n"
                "Harassment and illegal multiplaying are prohibited and punishable.\n"
                "Restrictions: Follow pkill rules at all times.\n",
            ),
            "LANTERN QUEST": (
                "Lantern Quest in Silverwatch.\nRecommended levels: 8-15\n"
                "Quest giver: Captain Rowan\nPrerequisite: Recruit Oath\n"
                "Rewards: 500 gold and 25 quest points\n"
                "Directions: Enter the portal from Market Square to Silverwatch.\n",
                "Lantern Quest in Silverwatch.\nRecommended levels: 8-15\n"
                "Quest giver: Captain Rowan\nPrerequisite: Recruit Oath\n"
                "Rewards: 500 gold and 25 quest points\n"
                "Directions: Enter the portal from Market Square to Silverwatch.\n",
            ),
            "SILVERWATCH": (
                "\x1b[1;33mSilverwatch\x1b[0m\nAuthor: Alden\nLevels: 8-15\n"
                "Directions: Take the carriage north or enter the portal from Myrlith.\n"
                "Silverwatch Town Map\n"
                "\x1b[32m[West Gate]---[Town Square]---[East Gate]\x1b[0m\n"
                "                   |  \\\n"
                "              [Armory]  [Watchtower]\n",
                "Silverwatch\nAuthor: Alden\nLevels: 8-15\n"
                "Directions: Take the carriage north or enter the portal from Myrlith.\n"
                "Silverwatch Town Map\n"
                "[West Gate]---[Town Square]---[East Gate]\n"
                "                   |  \\\n"
                "              [Armory]  [Watchtower]\n",
            ),
            "FROST GOLEM": (
                "This mob guards the upper pass of Silverwatch.\nMinimum level: 11\n"
                "Immune to cold, poison. Vulnerable to fire, bash.\n"
                "Drops: Runed Iron Blade, Frozen Core\n",
                "This mob guards the upper pass of Silverwatch.\nMinimum level: 11\n"
                "Immune to cold, poison. Vulnerable to fire, bash.\n"
                "Drops: Runed Iron Blade, Frozen Core\n",
            ),
            "RUNED IRON BLADE": (
                "This item is a finely etched longsword for Warrior fighters.\n"
                "Minimum level: 10. Worn on: wield.\n"
                "Stats: hitroll +3, damroll +4. Item flags: magic, glow, loyal.\n"
                "Dropped by Frost Golem. Sold by Bram's Armory.\n",
                "This item is a finely etched longsword for Warrior fighters.\n"
                "Minimum level: 10. Worn on: wield.\n"
                "Stats: hitroll +3, damroll +4. Item flags: magic, glow, loyal.\n"
                "Dropped by Frost Golem. Sold by Bram's Armory.\n",
            ),
            "BRAM'S ARMORY": (
                "Bram's Armory is the main weapon shop and merchant in Silverwatch.\n"
                "Sells: Runed Iron Blade, Oak Buckler, Healing Salve\n",
                "Bram's Armory is the main weapon shop and merchant in Silverwatch.\n"
                "Sells: Runed Iron Blade, Oak Buckler, Healing Salve\n",
            ),
            "COMBAT REGEN": (
                "Regeneration mechanic ticks restore hp, mana, and blood points.\n"
                "Resting and sleeping increase regen tick formula.\n",
                "Regeneration mechanic ticks restore hp, mana, and blood points.\n"
                "Resting and sleeping increase regen tick formula.\n",
            ),
        }
        for kw, (raw, plain) in docs.items():
            self.db.upsert_help_topic(
                primary_keyword=kw,
                min_level=0,
                aliases=[kw],
                keywords_raw=kw,
                body_raw_ansi=raw,
                body_plain=plain,
            )

    def test_hlist_860_pagination_interruption_retry_resume_no_duplicates(self) -> None:
        total_topics = 860
        immortal_topics = {"TOPIC_0010", "TOPIC_0250", "TOPIC_0859"}
        refused_topics = {"TOPIC_0020", "TOPIC_0400"}
        flaky_topics = {"TOPIC_0005", "TOPIC_0105", "TOPIC_0305", "TOPIC_0605"}
        flaky_seen: set[str] = set()
        fetch_counts: dict[str, int] = {}
        stopped = [False]

        hlist_lines = ["Help Topics in level range 0 to 100:"]
        for i in range(total_topics):
            if i in (200, 400, 600, 800):
                hlist_lines.append("[Hit Return to continue]")
            kw = f"TOPIC_{i:04d}"
            lvl = 99 if kw in immortal_topics else (i % 50)
            hlist_lines.append(f"{lvl:>3} {kw}")
        # Duplicate line in raw HLIST should be deduplicated
        hlist_lines.append("  0 TOPIC_0000")
        hlist_lines.append("--More--")
        hlist_lines.append(f"{total_topics} pages found.")

        def responder(cmd: str) -> list[str]:
            if cmd.startswith("hlist"):
                return hlist_lines
            kw = cmd.replace("help ", "", 1).strip().strip("'").upper()
            fetch_counts[kw] = fetch_counts.get(kw, 0) + 1
            if not stopped[0] and len(fetch_counts) == 250:
                stopped[0] = True
            if kw in immortal_topics:
                return ["That help topic is for immortals only."]
            if kw in refused_topics:
                return ["No help on that word."]
            if kw in flaky_topics and kw not in flaky_seen:
                flaky_seen.add(kw)
                return []  # transient empty failure
            return [
                f"\x1b[36mHelp entry for {kw}\x1b[0m",
                "[Hit Return to continue]",
                f"Documented mechanic description for {kw}.",
            ]

        gate1 = _FakeGate(responder)
        crawler1 = MasterCrawler(
            self.db,
            gate1,
            is_stopped=lambda: stopped[0],
            wall_clock=lambda: self.now[0],
            world_intel=self.intel,
            max_help_attempts=3,
            retry_backoff_base_sec=5.0,
        )
        rep1 = asyncio.run(crawler1.crawl_hlist_complete(char_name="Aldric", char_level=50))
        self.assertFalse(rep1["is_complete"])
        self.assertEqual(rep1["expected_total"], total_topics)
        self.assertEqual(rep1["manifest_total"], total_topics)
        self.assertEqual(rep1["latest_run"]["status"], "interrupted")

        # Close and reopen DB to verify persistent resume across restarts
        self.db.conn.close()
        stopped[0] = False
        self.now[0] += 60.0  # past backoff for earlier flaky topics
        self.db = BotDatabase(self.db_path, wall_clock=lambda: self.now[0])
        self.intel = WorldIntelligenceEngine(self.db, wall_clock=lambda: self.now[0])
        gate2 = _FakeGate(responder)
        crawler2 = MasterCrawler(
            self.db,
            gate2,
            is_stopped=lambda: False,
            wall_clock=lambda: self.now[0],
            world_intel=self.intel,
            max_help_attempts=3,
            retry_backoff_base_sec=5.0,
        )
        rep2 = asyncio.run(crawler2.crawl_hlist_complete(char_name="Aldric", char_level=50))
        # Advance wall clock to flush retries scheduled during pass 2
        if not rep2["is_complete"]:
            self.now[0] += 120.0
            rep2 = asyncio.run(crawler2.crawl_hlist_complete(char_name="Aldric", char_level=50))

        self.assertTrue(rep2["is_complete"])
        self.assertEqual(rep2["expected_total"], 860)
        self.assertEqual(rep2["manifest_total"], 860)
        self.assertEqual(rep2["acquired_count"], 855)
        self.assertEqual(rep2["immortal_only_count"], 3)
        self.assertEqual(rep2["refused_count"], 2)
        self.assertEqual(rep2["pending_count"], 0)
        self.assertEqual(rep2["retry_scheduled_count"], 0)
        self.assertEqual(rep2["failed_count"], 0)
        self.assertEqual(rep2["unaccounted_gap"], 0)
        self.assertEqual(rep2["completeness_pct"], 100.0)
        self.assertTrue(rep2["archive_integrity_ok"])
        # Non-flaky topics fetched strictly once across restart
        for i in range(total_topics):
            kw = f"TOPIC_{i:04d}"
            expected_calls = 2 if kw in flaky_topics else 1
            self.assertEqual(fetch_counts[kw], expected_calls, f"Duplicate/missing fetch for {kw}")

        # Running again is a complete no-op
        prev_len = len(gate2.sent)
        rep3 = asyncio.run(crawler2.crawl_hlist_complete(char_name="Aldric", char_level=50))
        self.assertTrue(rep3["is_complete"])
        self.assertEqual(len(gate2.sent), prev_len)

    def test_truncated_hlist_reports_unaccounted_gap(self) -> None:
        lines = [
            "Help Topics in level range 0 to 100:",
            "  0 ALPHA",
            "  0 BETA",
            "852 pages found.",
        ]
        gate = _FakeGate(lambda cmd: lines if cmd.startswith("hlist") else ["Body for entry."])
        crawler = MasterCrawler(self.db, gate, world_intel=self.intel)
        rep = asyncio.run(crawler.crawl_hlist_complete())
        self.assertFalse(rep["is_complete"])
        self.assertEqual(rep["expected_total"], 852)
        self.assertEqual(rep["manifest_total"], 2)
        self.assertEqual(rep["unaccounted_gap"], 850)

    def test_verbatim_archive_immutability_and_no_overwrite(self) -> None:
        raw_ansi = "\x1b[1;35m  Exact Title  \x1b[0m\nLine 1:   indented\n[A]---[B]\nTrailing line."
        plain = "  Exact Title  \nLine 1:   indented\n[A]---[B]\nTrailing line."
        responses = [raw_ansi.splitlines()]
        gate = _FakeGate(lambda _cmd: responses.pop(0) if responses else ["No help on that word."])
        crawler = MasterCrawler(self.db, gate, world_intel=self.intel)

        out1 = asyncio.run(crawler._fetch_and_store_help_topic("EXACT_TOPIC", char_name="Lyra"))
        self.assertEqual(out1, "captured")
        self.intel.index_all_help_topics(incremental=False)

        # Subsequent forced attempt returning refusal must NOT overwrite valid captured body
        out2 = asyncio.run(crawler._fetch_and_store_help_topic("EXACT_TOPIC", force_retry=True))
        self.assertEqual(out2, "skipped")

        archived = self.db.get_help_archive_entries("EXACT_TOPIC")
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0]["body_raw_ansi"], raw_ansi)
        self.assertEqual(archived[0]["body_plain"], plain)
        self.assertTrue(self.intel.verify_help_archive_integrity()["integrity_ok"])

        # Corrupting archive row is caught by SHA-256 verification
        self.db.conn.execute("UPDATE help_entry_archive SET body_plain = 'tampered' WHERE primary_keyword = 'EXACT_TOPIC'")
        self.db.conn.commit()
        check = self.intel.verify_help_archive_integrity()
        self.assertFalse(check["integrity_ok"])
        self.assertEqual(check["corrupted_count"], 1)

    def test_structured_extraction_all_15_categories(self) -> None:
        self._seed_sample_corpus()
        res1 = self.intel.index_all_help_topics(incremental=True)
        self.assertGreaterEqual(res1["topics_indexed"], 12)
        summary = self.db.get_world_intelligence_summary()
        found_cats = set(summary["entries_by_category"].keys())
        self.assertEqual(found_cats, set(WORLD_INTEL_CATEGORIES))

        # Incremental re-run indexes 0 unchanged entries
        res2 = self.intel.index_all_help_topics(incremental=True)
        self.assertEqual(res2["topics_indexed"], 0)

    def test_ascii_map_extraction_inferred_vs_confirmed_exits(self) -> None:
        self._seed_sample_corpus()
        self.intel.extract_help_entry("SILVERWATCH")
        maps = self.db.get_ascii_maps(area_name="Silverwatch")
        self.assertEqual(len(maps), 1)
        self.assertIn("[West Gate]---[Town Square]---[East Gate]", maps[0]["raw_map_plain"])
        self.assertIn("\x1b[32m", maps[0]["raw_map_ansi"])

        conns_before = self.db.get_ascii_map_connections(map_id=maps[0]["map_id"])
        self.assertGreaterEqual(len(conns_before), 4)
        self.assertTrue(all(c["connection_status"] == "inferred_map_connection" for c in conns_before))
        self.assertTrue(all(c["provenance"] == "map_inferred" for c in conns_before))

        # Insert discovered rooms and ONE verified exit (West Gate 4100 --east--> Town Square 4101)
        self.db.conn.execute(
            "INSERT INTO rooms (room_key, vnum, title, area, first_seen, last_seen) VALUES (?, ?, ?, ?, '2026-01-01', '2026-01-01')",
            ("4100", 4100, "West Gate", "Silverwatch"),
        )
        self.db.conn.execute(
            "INSERT INTO rooms (room_key, vnum, title, area, first_seen, last_seen) VALUES (?, ?, ?, ?, '2026-01-01', '2026-01-01')",
            ("4101", 4101, "Town Square", "Silverwatch"),
        )
        self.db.conn.execute(
            "INSERT INTO rooms (room_key, vnum, title, area, first_seen, last_seen) VALUES (?, ?, ?, ?, '2026-01-01', '2026-01-01')",
            ("4102", 4102, "East Gate", "Silverwatch"),
        )
        self.db.conn.execute(
            "INSERT INTO room_exits (from_room_key, direction, to_room_key, to_vnum, verified) VALUES ('4100', 'east', '4101', 4101, 1)"
        )
        self.db.conn.commit()

        rec = self.intel.reconcile_maps_with_live_rooms()
        self.assertEqual(rec["exits_confirmed"], 1)
        nav = self.intel.get_map_navigation_hints("Silverwatch")
        self.assertEqual(nav["associated_room_vnums"], [4100, 4101, 4102])
        self.assertEqual(len(nav["confirmed_live_exits"]), 1)
        self.assertEqual(nav["confirmed_live_exits"][0]["from_label"], "West Gate")
        self.assertEqual(nav["confirmed_live_exits"][0]["to_label"], "Town Square")
        self.assertEqual(nav["confirmed_live_exits"][0]["provenance"], "verified_mechanic")
        self.assertGreaterEqual(len(nav["inferred_map_connections"]), 3)
        self.assertTrue(
            all(e["connection_status"] == "inferred_map_connection" for e in nav["inferred_map_connections"])
        )

    def test_relationship_graph_and_command_catalogue_no_invention(self) -> None:
        self._seed_sample_corpus()
        self.intel.index_all_help_topics(incremental=True)

        drops = self.intel.query_relationships("Runed Iron Blade", entity_type="item", relation="drops_item", direction="in")
        self.assertTrue(any(r["src_name"] == "Frost Golem" for r in drops))
        prereqs = self.intel.query_relationships("Frostbolt", relation="requires_prerequisite", direction="out")
        self.assertTrue(any(r["dst_name"] == "Chill Touch" for r in prereqs))
        self.assertEqual(
            self.intel.query_relationships("Frost Golem", verified_only=True),
            [],
        )

        cap = self.db.get_command_capability("recall")
        self.assertIsNotNone(cap)
        self.assertIn("recall [destination]", cap["syntax"])
        self.assertIn("[destination]", cap["arguments"])
        self.assertFalse(cap["verified_live"])

        ok = self.intel.record_observed_command_response("recall", ["You pray for transportation!"])
        self.assertTrue(ok)
        cap_after = self.db.get_command_capability("recall")
        self.assertTrue(cap_after["verified_live"])
        self.assertIn("You pray for transportation!", cap_after["known_responses"])

        # Never invent capabilities for unknown commands
        fake = self.intel.record_observed_command_response("xyzzynotreal", ["Something happened."])
        self.assertFalse(fake)
        self.assertIsNone(self.db.get_command_capability("xyzzynotreal"))

    def test_provenance_precedence_and_contradiction_tracking(self) -> None:
        self.intel.record_fact("area", "Shadowfen", "min_level", 5, source="map:shadowfen", provenance="map_inferred", confidence=0.4)
        self.intel.record_fact("area", "Shadowfen", "min_level", 10, source="help:shadowfen", provenance="documented", confidence=0.75)
        self.intel.record_fact("area", "Shadowfen", "min_level", 14, source="player:note", provenance="player_observation", confidence=0.8)
        self.intel.record_fact("area", "Shadowfen", "min_level", 18, source="live:scan", provenance="live_observation", confidence=0.9)
        self.intel.record_fact("area", "Shadowfen", "min_level", 20, source="verified:run", provenance="verified_mechanic", confidence=1.0)

        rows = self.db.get_world_knowledge_entries(entry_key="area:shadowfen", limit=20)
        self.assertEqual(len(rows), 5)  # no silent overwrite

        eff = self.intel.get_effective_fact("area", "Shadowfen", "min_level")
        self.assertEqual(eff["effective_value"], 20)
        self.assertEqual(eff["effective_provenance"], "verified_mechanic")
        self.assertTrue(eff["has_contradiction"])
        self.assertGreaterEqual(len(eff["contradictions"]), 4)

    def test_cross_character_multiclass_recommendations_and_precedence(self) -> None:
        self._seed_sample_corpus()
        self.intel.index_all_help_topics(incremental=True)
        self.intel.ingest_structured_tables()
        # Add a live-verified area at the same level range to confirm precedence over documented Silverwatch
        self.intel.record_fact("area", "Sunhollow", "min_level", 9, source="live:survey", provenance="live_observation", confidence=0.9)
        self.intel.record_fact("area", "Sunhollow", "max_level", 15, source="live:survey", provenance="live_observation", confidence=0.9)

        # Reopen DB to simulate a second character session
        self.db.conn.close()
        self.db = BotDatabase(self.db_path)
        self.intel = WorldIntelligenceEngine(self.db)

        rec_multi = self.intel.recommend_for_character(
            level=12,
            classes=["Warrior", "Mage"],
            known_skills={"Bash"},
            equipped_items=set(),
            survivability_score=0.4,
            current_area="Silverwatch",
        )
        self.assertEqual(rec_multi["character_profile"]["effective_level"], 10)
        self.assertEqual(rec_multi["areas"][0]["area_name"], "Sunhollow")
        self.assertEqual(rec_multi["areas"][0]["provenance"], "live_observation")
        ab_map = {a["name"]: a for a in rec_multi["abilities"]}
        self.assertIn("Shieldbash", ab_map)
        self.assertTrue(ab_map["Shieldbash"]["ready"])
        self.assertIn("Frostbolt", ab_map)
        self.assertIn("Chill Touch", ab_map["Frostbolt"]["missing_prerequisites"])
        self.assertGreaterEqual(len(rec_multi["exploration_targets"]), 1)

        rec_cleric = self.intel.recommend_for_character(
            level=18,
            classes="Cleric",
            known_skills={"Sanctuary"},
            equipped_items={"Runed Iron Blade"},
        )
        self.assertNotIn("Sanctuary", {a["name"] for a in rec_cleric["abilities"]})
        self.assertNotIn("Runed Iron Blade", {g["item_name"] for g in rec_cleric["equipment"]})

    def test_runtime_integration_across_all_8_components(self) -> None:
        self._seed_sample_corpus()
        self.intel.index_all_help_topics(incremental=True)
        self.intel.ingest_structured_tables()
        self.db.upsert_cartobot_area(
            area="Silverwatch", slug="silverwatch", vnum_min=4100,
            vnum_max=4102, room_count=3, commit=True,
        )
        self.db.upsert_cartobot_room(
            vnum=4100, name="West Gate", area="Silverwatch",
            area_slug="silverwatch", flags="", visits=2, commit=True,
        )
        runtime_asset = b"synthetic planner map"
        self.db.upsert_knowledge_asset(
            asset_id="asset:synthetic-silverwatch-map",
            source_path="maps/silverwatch.dot",
            source_sha256=hashlib.sha256(runtime_asset).hexdigest(),
            content=runtime_asset,
            media_type="text/vnd.graphviz",
            asset_format="dot",
            provenance="synthetic_test_fixture",
            area_slug="silverwatch",
            area_name="Silverwatch",
            location_status="exact_area_map",
            metadata={"evidence_class": "synthetic"},
        )
        self.db.conn.close()

        brain = BotBrain(BotConfig(db_path=str(self.db_path)))
        try:
            # 1. BotBrain
            self.assertTrue(brain.record_world_command_response("recall", ["You vanish in a flash of light."]))
            diag = brain.get_diagnostics()
            self.assertGreater(diag["world_intelligence"]["entries_total"], 0)

            # 2. WorldMapper
            travel = brain.mapper.get_area_travel_hints("Silverwatch")
            self.assertTrue(any(t["method"] == "portal" for t in travel))
            map_targets = brain.mapper.get_unexplored_map_targets("Silverwatch")
            self.assertGreaterEqual(len(map_targets["inferred_map_connections"]), 1)
            self.assertTrue(map_targets["inferred_map_connections"][0]["requires_live_probe"])
            self.assertIn("exits_confirmed", brain.mapper.reconcile_ascii_maps())

            # 3. TaskPlanner
            prio = brain.planner.get_knowledge_guided_priorities(
                {"level": 12, "classes": ["Warrior", "Mage"], "class_name": "Warrior", "area": "Silverwatch", "room_area": "Silverwatch", "room_vnum": 4100}
            )
            self.assertGreaterEqual(len(prio["areas"]), 1)
            self.assertGreaterEqual(len(prio["equipment"]), 1)
            self.assertEqual(
                prio["map_assets"][0]["asset_id"],
                "asset:synthetic-silverwatch-map",
            )
            self.assertIn(
                "asset:synthetic-silverwatch-map",
                prio["knowledge_context"]["persistent_world_knowledge"]["map_asset_ids"],
            )
            # Planning itself carries the persistent knowledge references into the
            # selected task metadata; no outbound command or live transport is used.
            player_state = brain.db.get_character_state()
            player_state.update({
                "level": 12, "classes": ["Warrior", "Mage"], "class_name": "Warrior",
                "area": "Silverwatch", "room_area": "Silverwatch", "room_key": "4100",
                "room_vnum": 4100, "hp_cur": 100, "hp_max": 100,
                "mp_cur": 100, "mp_max": 100, "moves_cur": 100, "moves_max": 100,
            })
            planned = brain.planner.plan_next_task(player_state)
            planned_context = planned.metadata.get("knowledge_context", {}).get("persistent_world_knowledge", {})
            self.assertIn("asset:synthetic-silverwatch-map", planned_context.get("map_asset_ids", []))

            # 4. CombatEngine
            guidance = brain.combat.get_documented_combat_guidance(
                "Frost Golem", ["cast 'frostbolt'", "cast 'fireball'", "bash", "kick"]
            )
            self.assertEqual([a["action"] for a in guidance["avoid"]], ["cast 'frostbolt'"])
            self.assertEqual({a["action"] for a in guidance["prefer"]}, {"cast 'fireball'", "bash"})

            # 5. EquipmentManager
            gear = brain.equipment.get_recommended_gear_targets(12, "Warrior")
            self.assertTrue(any(g["item_name"] == "Runed Iron Blade" for g in gear))

            # 6. SkillsManager
            plan = brain.skills.get_recommended_training_plan(12, ["Warrior", "Mage"])
            self.assertTrue(any(p["name"] == "Shieldbash" for p in plan))

            # 7. QuestManager
            qguide = brain.quests.get_documented_quest_guidance("Lantern", player_level=12)
            self.assertTrue(any(m["name"] == "Lantern Quest" for m in qguide["matches"]))

            # 8. BotOrchestrator
            status = brain.orchestrator.build_status_payload()
            self.assertIn("world_intelligence", status)
            self.assertGreater(status["world_intelligence"]["relationships_total"], 0)
        finally:
            brain.db.conn.close()


    def test_persistent_context_retrieves_exact_map_area_room_and_domains(self) -> None:
        """Synthetic offline test for persistent DB search and asset lookup."""
        self.db.upsert_cartobot_area(
            area="Silverwatch",
            slug="silverwatch",
            vnum_min=4100,
            vnum_max=4102,
            room_count=3,
            commit=True,
        )
        self.db.upsert_cartobot_room(
            vnum=4100, name="West Gate", area="Silverwatch",
            area_slug="silverwatch", flags="danger", visits=17, commit=True,
        )
        self.db.upsert_cartobot_room(
            vnum=4101, name="Town Square", area="Silverwatch",
            area_slug="silverwatch", flags="", visits=22, commit=True,
        )
        self.db.upsert_cartobot_exit(
            from_vnum=4100, direction="east", to_vnum=4101,
            is_incomplete=False, raw_token="east", commit=True,
        )
        self.db.conn.execute(
            "INSERT INTO mob_drops (mob_name, item_name, drop_count, last_seen) VALUES (?, ?, ?, ?)",
            ("Frost Golem", "Runed Iron Blade", 3, "2026-12-28T00:00:00Z"),
        )
        self.db.conn.execute(
            "INSERT INTO shops (shop_key, shopkeeper, room_key, room_vnum, area, raw_list_text, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("4101::North Merchant", "North Merchant", "4101", 4101, "Silverwatch", "a steel shield 20 gold", "2026-12-28T00:00:00Z"),
        )
        self.db.conn.execute(
            "INSERT INTO shop_items (shop_key, item_name, price, currency, raw_line, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("4101::North Merchant", "a steel shield", 20, "gold", "a steel shield costs 20 gold", "2026-12-28T00:00:00Z"),
        )
        self.db.conn.execute(
            "INSERT INTO skills (class, type, level, name, adept_pct, min_pos, required_style, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("Warrior", "skill", 12, "Shieldbash", 80, "standing", "shield", "2026-12-28T00:00:00Z"),
        )
        self.db.conn.execute(
            "INSERT INTO quest_catalog (title, keyword, raw_text, created_at, updated_at, linked_areas_json, linked_mobs_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("Golem Hunt", "golem-hunt", "Defeat the Frost Golem in Silverwatch.", "2026-12-28T00:00:00Z", "2026-12-28T00:00:00Z", '["Silverwatch"]', '["Frost Golem"]'),
        )
        self.db.conn.execute(
            "INSERT INTO npc_instructions (npc, text, phrase, context, used, outcome, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("North Merchant", "Ask about repairs.", "repairs", "trainer and shop reference", 0, "unknown", "2026-12-28T00:00:00Z", "2026-12-28T00:00:00Z"),
        )
        self.db.conn.execute(
            "INSERT INTO scroll_requirements (item_key, item_name, character_name, min_int_seen, result, raw_text, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("scroll:scry", "a scroll of scry", "Aldric", 20, "too_low_int", "A scroll of scry requires 20 intelligence.", "2026-12-28T00:00:00Z"),
        )
        self.db.conn.execute(
            """
            INSERT INTO help_claims (
                claim_id, topic, entity_type, entity_name, category, predicate,
                claim_text, source_snippet, source_table, source_command,
                provenance, verification_status, confidence, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "claim:scry-spell", "scry", "spell", "Scry", "spell_effect",
                "effect", "Scry reveals a remote location.", "Scry reveals a remote location.",
                "help_topics", "help scry", "documented_help", "untested", 0.6,
                "2026-12-28T00:00:00Z", "2026-12-28T00:00:00Z",
            ),
        )

        asset_bytes = b"synthetic DOT map bytes"
        asset_sha = hashlib.sha256(asset_bytes).hexdigest()
        asset_id = "asset:test-silverwatch-map"
        self.db.upsert_knowledge_asset(
            asset_id=asset_id,
            source_path="maps/silverwatch.dot",
            source_sha256=asset_sha,
            content=asset_bytes,
            media_type="text/vnd.graphviz",
            asset_format="dot",
            provenance="synthetic_test_fixture",
            area_slug="silverwatch",
            area_name="Silverwatch",
            location_status="exact_area_map",
            metadata={"evidence_class": "synthetic"},
        )

        context = self.intel.get_persistent_world_context(
            area_name="Silverwatch",
            room_vnum=4100,
            query="Frost Golem",
            limit=12,
        )
        self.assertTrue(context["area"]["resolved"])
        self.assertEqual(context["rooms"][0]["vnum"], 4100)
        self.assertEqual(context["exits"][0]["direction"], "east")
        self.assertEqual(context["mob_area_association_status"], "not_available_in_capture")
        self.assertEqual(context["searched_domains"]["mob_drops"][0]["item_name"], "Runed Iron Blade")
        self.assertEqual(context["map_assets"][0]["asset_id"], asset_id)
        self.assertFalse(context["map_assets"][0]["verified_locally"])
        stored = self.db.get_knowledge_asset(asset_id)
        self.assertEqual(stored["content"], asset_bytes)
        self.assertEqual(hashlib.sha256(stored["content"]).hexdigest(), asset_sha)

        shop_context = self.intel.get_persistent_world_context(
            area_name="Silverwatch", query="North Merchant", limit=12
        )
        self.assertEqual(shop_context["searched_domains"]["shops"][0]["shopkeeper"], "North Merchant")
        self.assertEqual(shop_context["searched_domains"]["npc_instructions"][0]["npc"], "North Merchant")
        shop_item_context = self.intel.get_persistent_world_context(
            area_name="Silverwatch", query="steel shield", limit=12
        )
        self.assertEqual(shop_item_context["searched_domains"]["shop_items"][0]["item_name"], "a steel shield")

        skill_context = self.intel.get_persistent_world_context(
            area_name="Silverwatch", query="Shieldbash", limit=12
        )
        self.assertEqual(skill_context["searched_domains"]["skills"][0]["name"], "Shieldbash")

        quest_context = self.intel.get_persistent_world_context(
            area_name="Silverwatch", query="Golem Hunt", limit=12
        )
        self.assertEqual(quest_context["searched_domains"]["quest_catalog"][0]["keyword"], "golem-hunt")
        spell_context = self.intel.get_persistent_world_context(
            area_name="Silverwatch", query="Scry", limit=12
        )
        self.assertEqual(spell_context["searched_domains"]["help_claims"][0]["entity_type"], "spell")
        self.assertEqual(spell_context["searched_domains"]["scroll_requirements"][0]["item_name"], "a scroll of scry")
        self.assertFalse(spell_context["domain_table_presence"]["trainer_locations"])
        self.assertEqual(quest_context["evidence_class"], "offline_database_reference")
        self.assertFalse(quest_context["local_verification_performed"])



if __name__ == "__main__":
    unittest.main()
