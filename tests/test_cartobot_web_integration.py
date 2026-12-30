"""Comprehensive tests for Live Cartobot Web Integration, Offline Resilience, SAVEPOINT Rollback,
Unified Routing, Reconciliation, and CommandGate-Backed Live Verification.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dod_bot_pkg.area_readiness import AreaReadinessManager
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.cartobot_importer import (
    CartobotSyncConfig,
    CartobotSyncManager,
    get_cartobot_area_intelligence,
    import_cartobot_web_snapshot,
    is_town_of_blackmoor,
    load_cartobot_web_cache,
    parse_cartobot_vnums_html,
    reconcile_cartobot_with_local,
)
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.dev_research import DevTelnetResearchSession
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.mapper import (
    WorldMapper,
    analyze_world_connectivity,
    find_alternative_paths,
    find_shortest_path,
    plan_world_route,
)
from dod_bot_pkg.world_intelligence import WorldIntelligenceEngine


SAMPLE_INDEX_HTML = """
<html><body>
<h1>Cartobot World Map</h1>
<p>Snapshot updated: 2026-12-16T04:00:00Z</p>
<a href="areas.html">Areas</a>
<a href="vnums.html">Vnums</a>
<a href="mobs.html">Mobs</a>
<a href="items.html">Items</a>
<a href="maps/town_of_blackmoor.dot">Blackmoor DOT</a>
</body></html>
"""

SAMPLE_AREAS_HTML = """
<html><body>
<table>
<tr><th>Area</th><th>Vnums</th><th>Rooms</th><th>Unexplored</th><th>Danger Rooms</th><th>Status</th></tr>
<tr><td>Town of Blackmoor</td><td>#1700-#1740</td><td>12</td><td>2</td><td>3</td><td><a href="maps/town_of_blackmoor.dot">DOT</a></td></tr>
<tr><td>Knat</td><td>#3000-#3099</td><td>25</td><td>1</td><td>0</td><td>Hub city Lv 1-15</td></tr>
</table>
</body></html>
"""

SAMPLE_VNUMS_HTML = """
<html><body>
<table>
<tr><th>Vnum</th><th>Room Name</th><th>Area</th><th>Flags</th><th>Visits</th><th>Exits</th></tr>
<tr><td>#1700</td><td>Market Square</td><td>Town of Blackmoor</td><td>danger, safe</td><td>42</td><td>n:#1701 e:#1702 w:?</td></tr>
<tr><td>#1701</td><td>Temple Sanctuary</td><td>Town of Blackmoor</td><td>healer, no-fight</td><td>30</td><td>s:#1700</td></tr>
<tr><td>#1702</td><td>Eastern Gate</td><td>Town of Blackmoor</td><td></td><td>19</td><td>w:#1700 e:#1703(locked) n:#1729</td></tr>
<tr><td>#1729</td><td>Training Room</td><td>Town of Blackmoor</td><td>no-fight</td><td>25</td><td>s:#1702</td></tr>
<tr><td>#1703</td><td>Old Barracks</td><td>Town of Blackmoor</td><td>danger</td><td>4</td><td>w:#1702</td></tr>
</table>
</body></html>
"""

SAMPLE_MOBS_HTML = """
<html><body>
<table>
<tr><th>Mob</th><th>Keyword</th><th>Level</th><th>Wins</th><th>Flees</th><th>Deaths</th><th>Guessed Areas</th></tr>
<tr><td>Guildmaster Thorin</td><td>thorin</td><td>50</td><td>0</td><td>0</td><td>0</td><td>Town of Blackmoor</td></tr>
<tr><td>(AFK) Loriska is idling here.</td><td>loriska</td><td>10</td><td>0</td><td>0</td><td>0</td><td>Knat</td></tr>
<tr><td>a scurrying goblin</td><td>goblin</td><td>4</td><td>18</td><td>0</td><td>0</td><td>Hobgoblin Keep</td></tr>
</table>
</body></html>
"""

SAMPLE_ITEMS_HTML = """
<html><body>
<table>
<tr><th>Item</th><th>How Obtained</th><th>Source</th><th>Area</th><th>Room</th><th>Price</th><th>Stats</th></tr>
<tr><td>iron longsword</td><td>shop</td><td>Weapon Smith</td><td>Town of Blackmoor</td><td>#1700 Market Square</td><td>25 gold</td><td>lvl:5 slot:wield</td></tr>
<tr><td>goblin buckler</td><td>drop</td><td>a scurrying goblin</td><td>Hobgoblin Keep</td><td>#4101</td><td></td><td>lvl:4 slot:shield</td></tr>
</table>
</body></html>
"""

SAMPLE_DOT_MAP = """
digraph town_of_blackmoor {
  "1700" [label="1700: Market Square"];
  "1704" [label="1704: Hidden Courtyard"];
  "1700" -> "1704" [label="s"];
}
"""


class TestCartobotWebIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "cartobot_web_test.db"
        self.db = BotDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _seed_sample_local_world(self) -> None:
        # Local empirical room 1700 matches Market Square, plus 1702 with conflicting title/area/exit
        rk_1700 = self.db.upsert_room(
            1700,
            "Market Square",
            "Town of Blackmoor",
            visited=True,
            provenance="live_observation",
            verification_status="verified",
        )
        rk_1702 = self.db.upsert_room(
            1702,
            "Western Gate",
            "Wrong Area",
            visited=True,
            provenance="live_observation",
            verification_status="verified",
        )
        self.db.upsert_room_exit(
            from_room_key=rk_1700,
            direction="east",
            to_room_key=rk_1702,
            to_vnum=1705,  # intentional conflict vs Cartobot's #1702
            verified=True,
            provenance="live_observation",
        )

    def test_01_parsers_blackmoor_danger_guard_and_afk_filtering(self) -> None:
        self.assertTrue(is_town_of_blackmoor("Town of Blackmoor"))
        parsed = parse_cartobot_vnums_html(SAMPLE_VNUMS_HTML)
        rooms_by_vnum = {r["vnum"]: r for r in parsed["rooms"]}
        self.assertIn(1700, rooms_by_vnum)
        self.assertNotIn("danger", rooms_by_vnum[1700]["flags"].split(","))
        self.assertIn("town_caution_ignored", rooms_by_vnum[1700]["flags"])

        exits = parsed["exits"]
        w_exit = next(e for e in exits if e["from_vnum"] == 1700 and e["direction"] == "west")
        self.assertTrue(w_exit["is_incomplete"])
        self.assertIsNone(w_exit["to_vnum"])
        locked_exit = next(e for e in exits if e["from_vnum"] == 1702 and e["direction"] == "east")
        self.assertTrue(locked_exit["is_locked"])
        self.assertEqual(locked_exit["to_vnum"], 1703)

    def test_02_sync_manager_status_modes_and_fault_isolation(self) -> None:
        wi = WorldIntelligenceEngine(self.db)

        # Disabled mode
        mgr_off = CartobotSyncManager(self.db, CartobotSyncConfig(enabled=False))
        res_dis = mgr_off.sync_now(force=True)
        self.assertEqual(res_dis["status"], "disabled")
        self.assertFalse(res_dis["ok"])

        # Network / DNS offline error never raises
        def _offline_fetcher(_url: str, _hdrs: dict, _to: float):
            raise urllib.error.URLError("DNS resolution failed")

        mgr_net = CartobotSyncManager(self.db, CartobotSyncConfig(max_retries=0), fetcher=_offline_fetcher)
        res_net = mgr_net.sync_now(force=True)
        self.assertEqual(res_net["status"], "offline")
        self.assertFalse(res_net["imported"])

        # HTTP 429 rate limited never raises
        def _rate_fetcher(_url: str, _hdrs: dict, _to: float):
            return 429, {}, "Too Many Requests"

        res_429 = CartobotSyncManager(self.db, CartobotSyncConfig(max_retries=0), fetcher=_rate_fetcher).sync_now(force=True)
        self.assertEqual(res_429["status"], "rate_limited")

        # HTTP 500 error never raises
        def _err_fetcher(_url: str, _hdrs: dict, _to: float):
            return 500, {}, "Server Error"

        res_500 = CartobotSyncManager(self.db, CartobotSyncConfig(max_retries=0), fetcher=_err_fetcher).sync_now(force=True)
        self.assertEqual(res_500["status"], "http_error")

        # Garbled non-table HTML -> parse_error, zero crashes
        def _bad_html(_url: str, _hdrs: dict, _to: float):
            return 200, {}, "<<<BROKEN GARBAGE NOT A TABLE>>>"

        res_bad = CartobotSyncManager(self.db, CartobotSyncConfig(max_retries=0), fetcher=_bad_html).sync_now(force=True)
        self.assertEqual(res_bad["status"], "parse_error")

        # Valid full sync + ETag 304 unchanged skip + SHA-256 skip
        pages = {
            "index.html": SAMPLE_INDEX_HTML,
            "areas.html": SAMPLE_AREAS_HTML,
            "vnums.html": SAMPLE_VNUMS_HTML,
            "mobs.html": SAMPLE_MOBS_HTML,
            "items.html": SAMPLE_ITEMS_HTML,
            "maps/town_of_blackmoor.dot": SAMPLE_DOT_MAP,
        }

        def _ok_fetcher(url: str, hdrs: dict, _to: float):
            for pg, body in pages.items():
                if url.endswith("/" + pg):
                    tag = f'"{pg}-v1"'
                    if hdrs.get("If-None-Match") == tag:
                        return 304, {"etag": tag}, ""
                    return 200, {"etag": tag}, body
            return 404, {}, ""

        sync_ok = CartobotSyncManager(
            self.db,
            CartobotSyncConfig(interval_sec=3600.0, max_retries=0),
            fetcher=_ok_fetcher,
            world_intel=wi,
        )
        res_ok = sync_ok.sync_now(force=True)
        self.assertEqual(res_ok["status"], "ok", msg=f"Cartobot sync failure details: {res_ok!r}")
        self.assertTrue(res_ok["imported"])
        self.assertEqual(res_ok["stats"]["mobs"], 2)  # AFK Loriska filtered!
        projected = self.db.conn.execute(
            "SELECT COUNT(*) FROM world_knowledge_entries WHERE source_topic = 'CARTOBOT_WEB'"
        ).fetchone()[0]
        self.assertGreater(projected, 0, "World-intelligence priors must sync after the import transaction commits")

        # 304 ETag -> unchanged
        res_304 = sync_ok.sync_now(force=True)
        self.assertEqual(res_304["status"], "unchanged")
        self.assertFalse(res_304["imported"])

        # Offline cache remains intact
        cache = load_cartobot_web_cache(self.db)
        self.assertTrue(cache["cached"])
        self.assertGreaterEqual(cache["counts"]["cartobot_rooms"], 5)

        # Area readiness advisory keeps Town of Blackmoor danger_rooms == 0
        ar_mgr = AreaReadinessManager(self.db, world_intel=wi)
        adv = ar_mgr.get_cartobot_area_advisory("Town of Blackmoor")
        self.assertEqual(adv["danger_rooms"], 0)
        self.assertIn(1701, adv["healer_vnums"])

    def test_03_savepoint_rollback_atomicity_and_reconciliation(self) -> None:
        self._seed_sample_local_world()
        before_rooms = self.db.list_cartobot_rooms()
        self.assertEqual(len(before_rooms), 0)

        with self.assertRaises(RuntimeError):
            import_cartobot_web_snapshot(
                self.db,
                {
                    "areas": [{"area": "Test Zone", "room_count": 2}],
                    "rooms": [{"vnum": 9999, "name": "Temp", "area": "Test Zone"}],
                },
                _inject_failure_after_areas=True,
            )

        # SAVEPOINT rolled back cartobot_areas too!
        self.assertEqual(len(self.db.list_cartobot_areas()), 0)
        self.assertEqual(len(self.db.list_cartobot_rooms()), 0)

        # Now import real snapshot and verify reconciliation preserves local empirical room 1702
        imp = import_cartobot_web_snapshot(
            self.db,
            {
                "areas": [{"area": "Town of Blackmoor", "vnum_min": 1700, "vnum_max": 1740, "danger_rooms": 5}],
                "rooms": [
                    {"vnum": 1700, "name": "Market Square", "area": "Town of Blackmoor", "flags": "danger"},
                    {"vnum": 1701, "name": "Temple Sanctuary", "area": "Town of Blackmoor", "flags": "healer,no-fight"},
                    {"vnum": 1702, "name": "Eastern Gate", "area": "Town of Blackmoor", "flags": ""},
                ],
                "exits": [
                    {"from_vnum": 1700, "direction": "north", "to_vnum": 1701},
                    {"from_vnum": 1700, "direction": "east", "to_vnum": 1702},
                    {"from_vnum": 1700, "direction": "west", "to_vnum": None, "is_incomplete": True, "raw_token": "w:?"},
                ],
            },
        )
        self.assertEqual(imp["status"], "ok")
        local_1702 = self.db.get_room("1702::Western Gate::Wrong Area")
        self.assertEqual(local_1702["title"], "Western Gate")  # NEVER overwritten!
        self.assertEqual(local_1702["area"], "Wrong Area")

        # Discrepancies captured cleanly
        discs = self.db.list_cartobot_discrepancies(limit=50)
        cats = {d["category"] for d in discs}
        self.assertIn("missing_local_room", cats)
        self.assertIn("title_mismatch", cats)
        self.assertIn("area_mismatch", cats)
        self.assertIn("exit_conflict", cats)
        self.assertIn("missing_local_exit", cats)
        self.assertIn("incomplete_exit", cats)

    def test_04_unified_routing_alternative_paths_connectivity_and_healer(self) -> None:
        # Local rooms A(1700) and C(1702) exist locally, connected ONLY via Cartobot B(1701) or alternative corridor
        rk_a = self.db.upsert_room(1700, "Market Square", "Town of Blackmoor", visited=True)
        rk_c = self.db.upsert_room(1702, "Eastern Gate", "Town of Blackmoor", visited=True)

        import_cartobot_web_snapshot(
            self.db,
            {
                "rooms": [
                    {"vnum": 1700, "name": "Market Square", "area": "Town of Blackmoor", "flags": "danger"},
                    {"vnum": 1701, "name": "Temple Sanctuary", "area": "Town of Blackmoor", "flags": "healer,no-fight"},
                    {"vnum": 1702, "name": "Eastern Gate", "area": "Town of Blackmoor", "flags": ""},
                ],
                "exits": [
                    {"from_vnum": 1700, "direction": "north", "to_vnum": 1701},
                    {"from_vnum": 1701, "direction": "east", "to_vnum": 1702},
                    {"from_vnum": 1700, "direction": "east", "to_vnum": 1702},
                ],
            },
        )

        # Strict default find_shortest_path refuses unverified Cartobot bridge
        self.assertIsNone(find_shortest_path(self.db, rk_a, rk_c))

        # Opt-in unified find_shortest_path & plan_world_route succeed
        p_cb = find_shortest_path(self.db, rk_a, rk_c, allow_cartobot=True)
        self.assertIsNotNone(p_cb)
        self.assertEqual(p_cb, [("east", rk_c)])

        w_route = plan_world_route(self.db, rk_a, rk_c, allow_cartobot=True)
        self.assertTrue(w_route["found"])
        self.assertTrue(w_route["uses_cartobot"])
        self.assertFalse(w_route["verified_only"])

        # K-alternative paths finds both east direct and north->east detour
        alts = find_alternative_paths(self.db, rk_a, rk_c, k=3, allow_cartobot=True)
        self.assertGreaterEqual(len(alts), 2)

        # Connectivity report highlights Cartobot-unlocked reachability
        conn = analyze_world_connectivity(self.db, start_room_key=rk_a, include_cartobot=True)
        self.assertGreater(conn["cartobot_unlocked_additional_rooms"], 0)

        # Nearest healer/sanctuary & area route planning
        gate = CommandGate(self.db, lambda _c: asyncio.sleep(0, result=["Ok."]))
        mapper = WorldMapper(self.db, gate, is_stopped=lambda: False)
        healer = mapper.find_nearest_healer_or_sanctuary(start_room_key=rk_a, allow_cartobot=True)
        self.assertIsNotNone(healer)
        self.assertEqual(healer["vnum"], 1701)
        self.assertTrue(healer["is_healer"])

        area_route = mapper.plan_route_to_area("Town of Blackmoor", start_room_key=rk_a, allow_cartobot=True)
        self.assertTrue(area_route["found"])

    def test_05_dev_research_live_cartobot_verification_through_command_gate(self) -> None:
        brain = BotBrain(
            BotConfig(db_path=self.db_path, mud_host="127.0.0.1", mud_port=4000, cartobot_sync_enabled=False),
        )
        try:
            rk_a = brain.db.upsert_room(1700, "Market Square", "Town of Blackmoor", visited=True)
            brain.db.update_character_vitals(
                char_name="Vaelorik",
                level=3,
                room_key=rk_a,
                room_vnum=1700,
                room_title="Market Square",
                room_area="Town of Blackmoor",
            )
            import_cartobot_web_snapshot(
                brain.db,
                {
                    "rooms": [
                        {"vnum": 1700, "name": "Market Square", "area": "Town of Blackmoor"},
                        {"vnum": 1701, "name": "Temple Sanctuary", "area": "Town of Blackmoor", "flags": "healer"},
                    ],
                    "exits": [
                        {"from_vnum": 1700, "direction": "north", "to_vnum": 1701},
                    ],
                },
            )

            sent_cmds: list[str] = []

            async def fake_telnet_transport(cmd: str) -> list[str]:
                sent_cmds.append(cmd)
                c = cmd.strip().lower()
                if c == "look":
                    st_now = brain.db.get_character_state()
                    if st_now.get("room_vnum") == 1701:
                        return ["Temple Sanctuary", "Quiet sanctuary.", "[Exits: south]", "<100/100hp 50/50m 100/100mv>"]
                    return ["Market Square", "Cobbled square.", "[Exits: north]", "<100/100hp 50/50m 100/100mv>"]
                if c == "north":
                    rk_b = brain.db.upsert_room(1701, "Temple Sanctuary", "Town of Blackmoor", visited=True)
                    brain.db.update_character_vitals(
                        room_key=rk_b, room_vnum=1701, room_title="Temple Sanctuary", room_area="Town of Blackmoor"
                    )
                    return ["Temple Sanctuary", "Quiet sanctuary.", "[Exits: south]", "<100/100hp 50/50m 100/100mv>"]
                if c == "south":
                    brain.db.update_character_vitals(
                        room_key=rk_a, room_vnum=1700, room_title="Market Square", room_area="Town of Blackmoor"
                    )
                    return ["Market Square", "Cobbled square.", "[Exits: north]", "<100/100hp 50/50m 100/100mv>"]
                return ["Ok."]

            class _DummyTelnetClient:
                def is_connected(self) -> bool:
                    return True

            dummy_client = _DummyTelnetClient()
            gate = CommandGate(brain.db, fake_telnet_transport, is_stopped=lambda: False)
            brain.bind_command_gate(gate)
            brain.kill_switch_active = False
            brain.login.state = LoginState.LOGGED_IN
            sess = DevTelnetResearchSession(brain, auto_reconnect=False)
            sess.client = dummy_client
            brain.attach_dev_research_telnet(dummy_client, research_session=sess)
            sess._status = "active"

            async def _run() -> dict:
                return await sess.verify_cartobot_claims_live(max_rooms=4)

            res = asyncio.run(_run())
            self.assertIn("look", sent_cmds)
            self.assertIn("north", sent_cmds)
            self.assertIn(1700, res["verified_rooms"])
            self.assertTrue(any(e["direction"] == "north" and e["to_vnum"] == 1701 for e in res["confirmed_exits"]))
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()
