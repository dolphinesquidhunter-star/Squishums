"""Brain-level regression tests for /LL.txt death-chain fixes, spell posture recovery,
parser/DB hygiene, Chronicle/quest ladder isolation, and cross-sea travel fallback.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.parser import StreamParser, is_non_mob_entity
from dod_bot_pkg.planner import PlannedTask


class FakeClock:
    def __init__(self, start: float = 10000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += dt
        return self.t


class TestLLDeathChainAndWorldHygiene(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_brain(self, clock: FakeClock | None = None) -> BotBrain:
        cfg = BotConfig(
            db_path=str(self.db_path),
            profiles_path=str(Path(self.tmp.name) / "missing_profiles.json"),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg)
        if clock is not None:
            brain.gate._clock = clock
            brain.survival._clock = clock
            brain.combat._clock = clock
            if brain.live_intel is not None:
                brain.live_intel._clock = clock
            brain.orchestrator._clock = clock
        return brain

    def test_ll_rest_sprawl_too_relaxed_stands_and_casts_cure_light(self) -> None:
        clock = FakeClock()
        brain = self._make_brain(clock)
        try:
            rk_study = brain.db.upsert_room(1697, "Study", "Hobgoblin Keep", visited=True)
            brain.db.upsert_skill("Cleric", "spell", 1, "cure light", 75)
            brain.db.upsert_character_skill(
                char_name="Loriska",
                class_name="Cleric",
                skill_type="spell",
                skill_name="cure light",
                unlocked_level=1,
                current_pct=21,
                adept_pct=75,
                category="survival",
            )
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=5,
                hp_cur=8,
                hp_max=64,
                resource_type="m",
                resource_cur=21,
                resource_max=146,
                mv_cur=221,
                mv_max=240,
                room_vnum=1697,
                room_key=rk_study,
                room_title="Study",
                room_area="Hobgoblin Keep",
                position="standing",
                prompt_verified=1,
            )

            # Exact /LL.txt L1707-1710 & L1800 position messages must mark position='resting'
            brain.on_incoming_line("You sprawl out haphazardly.", "You sprawl out haphazardly.")
            self.assertEqual(brain.db.get_character_state()["position"], "resting")

            brain.db.update_character_vitals(position="standing")
            brain.on_incoming_line("You're too relaxed to cast that spell.", "You're too relaxed to cast that spell.")
            self.assertEqual(brain.db.get_character_state()["position"], "resting")

            brain.db.update_character_vitals(position="standing")
            brain.on_incoming_line("Nah... You feel too relaxed...", "Nah... You feel too relaxed...")
            self.assertEqual(brain.db.get_character_state()["position"], "resting")

            # Simulate MUD refusing first cast while DB temporarily thinks standing, then succeeding after stand
            brain.db.update_character_vitals(position="standing")
            sent: list[str] = []
            mud_resting = True

            async def heal_transport(cmd: str) -> list[str]:
                nonlocal mud_resting
                sent.append(cmd)
                if cmd == "stand":
                    mud_resting = False
                    return [
                        "You gather yourself and stand up.",
                        "[BOT|8/64hp 21/146m 0/15bp 221/240mv evil 53715/40035 day Room:<#1697>  Style:E Flags:] >",
                    ]
                if cmd == "cast 'cure light'":
                    if mud_resting:
                        return [
                            "You're too relaxed to cast that spell.",
                            "[BOT|8/64hp 21/146m 0/15bp 221/240mv evil 53715/40035 day Room:<#1697>  Style:E Flags:] >",
                        ]
                    return [
                        "You feel better!",
                        "[BOT|20/64hp 11/146m 0/15bp 221/240mv evil 53715/40035 day Room:<#1697>  Style:E Flags:] >",
                    ]
                return ["Ok."]

            brain.kill_switch_active = False
            brain.gate = CommandGate(brain.db, heal_transport, clock=clock, is_stopped=lambda: brain.kill_switch_active)
            brain.survival.gate = brain.gate
            res = asyncio.run(brain.survival.cast_best_out_of_combat_heal(max_casts=1, target_hp=52))
            self.assertTrue(res["healed"])
            self.assertEqual(res["casts"], 1)
            self.assertEqual(sent, ["cast 'cure light'", "stand", "cast 'cure light'"])
            self.assertEqual(res["hp_after"], 20)
            self.assertEqual(brain.db.get_character_state()["hp_cur"], 20)
            self.assertEqual(brain.db.get_character_state()["position"], "standing")
        finally:
            brain.db.close()

    def test_ll_rest_stall_guard_never_walks_back_into_ankheg_under_half_hp(self) -> None:
        clock = FakeClock()
        brain = self._make_brain(clock)
        try:
            rk_study = brain.db.upsert_room(1697, "Study", "Hobgoblin Keep", visited=True)
            rk_corr = brain.db.upsert_room(1701, "Southern Mirror Corridor", "Hobgoblin Keep", visited=True)
            brain.db.upsert_room_exit(rk_study, "north", to_room_key=rk_corr, to_vnum=1701, verified=True)
            brain.db.upsert_room_exit(rk_corr, "south", to_room_key=rk_study, to_vnum=1697, verified=True)
            brain.db.set_kv("bootstrap_done", True)
            brain.db.set_kv("starter_bootstrap_done", True)
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=5,
                hp_cur=8,
                hp_max=64,
                resource_type="m",
                resource_cur=13,
                resource_max=146,
                mv_cur=221,
                mv_max=240,
                room_vnum=1697,
                room_key=rk_study,
                room_title="Study",
                room_area="Hobgoblin Keep",
                position="resting",
                prompt_verified=1,
            )

            sent: list[str] = []

            async def rest_transport(cmd: str) -> list[str]:
                sent.append(cmd)
                if cmd == "rest":
                    return [
                        "You are already resting.",
                        "[BOT|8/64hp 13/146m 0/15bp 221/240mv evil 53715/40035 day Room:<#1697>  Style:E Flags:] >",
                    ]
                return ["Ok."]

            brain.gate = CommandGate(brain.db, rest_transport, clock=clock, is_stopped=lambda: brain.kill_switch_active)
            brain.survival.gate = brain.gate
            brain.combat.gate = brain.gate
            brain.mapper.gate = brain.gate
            brain.orchestrator.gate = brain.gate

            class RestOnlyPlanner:
                def plan_next_task(self, _st):
                    return PlannedTask(
                        task_type="rest",
                        category="survival",
                        reason="RECOVERING (hp=12%<80%, mana=8%<40%)",
                    )

            brain.orchestrator.planner = RestOnlyPlanner()
            brain.login.state = LoginState.LOGGED_IN
            brain.kill_switch_active = False
            brain.orchestrator.start("#botstart")

            for _ in range(5):
                clock.advance(5.0)
                asyncio.run(brain.orchestrator.step_once())

            self.assertNotIn("north", sent)
            self.assertNotIn("south", sent)
            self.assertNotIn("recall", sent)
            stalls = brain.db.conn.execute(
                "SELECT COUNT(*) FROM autonomous_diagnoses WHERE category = 'stalled_objective'"
            ).fetchone()[0]
            self.assertEqual(stalls, 0)

            # Also verify _run_no_task_recovery itself forbids explore & recall under 50% HP
            explore_mock = unittest.mock.AsyncMock(return_value=1)
            brain.mapper.explore = explore_mock  # type: ignore[method-assign]
            asyncio.run(brain.orchestrator._run_no_task_recovery())
            self.assertEqual(explore_mock.await_count, 0)
        finally:
            brain.db.close()

    def test_ll_ankheg_flee_acid_blast_and_corpse_vnum_sync_not_overwritten_by_soul_pull(self) -> None:
        clock = FakeClock()
        brain = self._make_brain(clock)
        try:
            rk_hub = brain.db.upsert_room(1716, "Underground Hideout", "Hobgoblin Keep", visited=True)
            rk_study = brain.db.upsert_room(1697, "Study", "Hobgoblin Keep", visited=True)
            rk_magic = brain.db.upsert_room(1730, "Magical Room", "Hobgoblin Keep", visited=True)

            # 1) Parser recognizes ankheg flee acid blast & bleeding lines from /LL.txt L1689-1691
            p = StreamParser()
            ev_acid = p.feed_line("In an attempt to flee, the ankheg squirts a blast of acid!")
            self.assertTrue(any(e.kind == "combat_incoming" and e.data.get("special_attack") == "acid" for e in ev_acid))
            self.assertTrue(p.feed_line("You've been hit!"))
            self.assertTrue(p.feed_line("You wish that your wounds would stop BLEEDING so much!"))

            # 2) Simulate stale room_key (#1716) while character actually receives prompts from #1697
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=5,
                hp_cur=28,
                hp_max=64,
                resource_type="m",
                resource_cur=13,
                resource_max=146,
                mv_cur=219,
                mv_max=240,
                room_vnum=1697,
                room_key=rk_hub,  # intentionally stale mismatch
                room_title="Underground Hideout",
                room_area="Hobgoblin Keep",
                in_combat=1,
                prompt_verified=1,
            )
            brain.login.state = LoginState.LOGGED_IN
            brain.kill_switch_active = False
            brain.orchestrator.start("#botstart")
            brain.combat.feed_line("an ankheg decimates you!")
            brain.on_incoming_line(
                "[BOT|-3/64hp 13/146m 0/15bp 219/240mv evil 53715/40035 day Room:<#1697>  Style:E Flags:] >",
                "[BOT|-3/64hp 13/146m 0/15bp 219/240mv evil 53715/40035 day Room:<#1697>  Style:E Flags:] >",
                True,
            )
            self.assertEqual(brain.db.get_character_state()["room_key"], rk_study)
            corpse = brain.db.get_kv("corpse_recovery")
            self.assertIsNotNone(corpse)
            self.assertEqual(corpse["room_key"], rk_study)
            self.assertEqual(corpse["room_vnum"], 1697)

            # 3) Soul pull prompt in #1730 and PLAYER_DEATH_RE text must NOT overwrite #1697 corpse location
            for line in (
                "...Everything begins to fade to black.",
                "However, before your deity comes to collect your soul, a strong magical force pulls you into one direction.",
                "[BOT|1/52hp 13/141m 0/15bp 219/140mv evil 51001/42749 day Room:<#1730>  Style:E Flags:] >",
            ):
                brain.on_incoming_line(line, line, line.startswith("[BOT|"))

            corpse_after = brain.db.get_kv("corpse_recovery")
            self.assertIsNotNone(corpse_after)
            self.assertEqual(corpse_after["room_key"], rk_study)
            self.assertEqual(corpse_after["room_vnum"], 1697)
        finally:
            brain.db.close()

    def test_parser_db_hygiene_and_chronicle_area_ladder_gates(self) -> None:
        self.assertTrue(
            is_non_mob_entity(
                "The sound of battle rings throughout the keep as reinforcements march along the corridor."
            )
        )
        self.assertTrue(is_non_mob_entity("you are carrying a wooden shield"))
        self.assertTrue(is_non_mob_entity("you kill the hobgoblin guard"))

        clock = FakeClock()
        brain = self._make_brain(clock)
        try:
            # Insert polluted rows and ensure cleanup_polluted_records scrubs them cleanly
            brain.db.conn.execute(
                "INSERT INTO mobs (name, aggro, first_seen, last_seen) VALUES (?, 0, '2026-01-01', '2026-01-01')",
                ("You are carrying a rusty sword and ten coins.",),
            )
            brain.db.conn.execute(
                "INSERT INTO rooms (room_key, vnum, title, area, visited, first_seen, last_seen) VALUES (?, ?, ?, ?, 1, '2026-01-01', '2026-01-01')",
                ("999001::Ok.::Midgaard", 999001, "Ok.", "Midgaard"),
            )
            brain.db.conn.execute(
                "INSERT INTO area_ladder (area, min_level, max_level, source, updated_at) VALUES (?, 1, 10, 'world_intel:documented', '2026-01-01')",
                ("Kill Yigos",),
            )
            brain.db.conn.execute(
                "INSERT INTO area_ladder (area, min_level, max_level, source, updated_at) VALUES (?, 1, 10, 'world_intel:documented', '2026-01-01')",
                ("Test",),
            )
            brain.db.conn.commit()
            removed = brain.db.cleanup_polluted_records()
            self.assertGreaterEqual(removed["mobs"], 1)
            self.assertGreaterEqual(removed["ladder"], 2)
            self.assertGreaterEqual(removed["rooms"], 1)
            self.assertIsNone(
                brain.db.conn.execute("SELECT 1 FROM area_ladder WHERE LOWER(area) IN ('test', 'kill yigos')").fetchone()
            )
            self.assertIsNone(
                brain.db.conn.execute("SELECT 1 FROM rooms WHERE room_key = '999001::Ok.::Midgaard'").fetchone()
            )

            # Index a Chronicle area topic with readability min_level=4 (no explicit level range) -> must store None
            brain.db.upsert_help_topic(
                "CHRONICLE KEEP",
                4,
                ["CHRONICLE KEEP"],
                "CHRONICLE KEEP",
                "Chronicles of the DoD: Keep of Ash and Shadow.",
                "Chronicles of the DoD: Keep of Ash and Shadow.",
            )
            brain.db.upsert_help_topic(
                "Test",
                1,
                ["TEST"],
                "TEST",
                "A beginner trial quest objective in Knat.",
                "A beginner trial quest objective in Knat.",
            )
            brain.db.upsert_help_topic(
                "Kill Yigos",
                1,
                ["KILL YIGOS"],
                "KILL YIGOS",
                "Quest objective: hunt Yigos the hobgoblin king.",
                "Quest objective: hunt Yigos the hobgoblin king.",
            )
            brain.db.upsert_help_topic(
                "Becklineon Castle",
                20,
                ["BECKLINEON CASTLE"],
                "BECKLINEON CASTLE",
                "Area: Becklineon Castle (Levels 20 - 45). Guards defend the gate.",
                "Area: Becklineon Castle (Levels 20 - 45). Guards defend the gate.",
            )

            res_chron = brain.world_intel.extract_help_entry("CHRONICLE KEEP")
            self.assertIn("area", res_chron["categories"])
            chron_entry = brain.db.get_world_knowledge_entries(category="area", name_query="Chronicle Keep")[0]
            self.assertIsNone(chron_entry["structured"]["min_level"])

            res_test = brain.world_intel.extract_help_entry("Test")
            self.assertIn("quest", res_test["categories"])
            self.assertNotIn("area", res_test["categories"])

            res_yigos = brain.world_intel.extract_help_entry("Kill Yigos")
            self.assertIn("quest", res_yigos["categories"])
            self.assertNotIn("area", res_yigos["categories"])

            brain.world_intel.extract_help_entry("Becklineon Castle")
            brain.ladder.sync_area_ladder_from_world_knowledge()
            ladder_names = {r["area"].lower(): r for r in brain.db.get_area_ladder()}
            self.assertNotIn("test", ladder_names)
            self.assertNotIn("kill yigos", ladder_names)
            self.assertNotIn("chronicle keep", ladder_names)
            self.assertIn("becklineon castle", ladder_names)
            self.assertGreaterEqual(int(ladder_names["becklineon castle"]["min_level"]), 35)

            # Lv5 character must be gated from Becklineon Castle
            brain.db.update_character_vitals(level=5, hp_cur=64, hp_max=64, mv_cur=200, mv_max=200)
            readiness = brain.area_readiness.evaluate_area_for_mapping("Becklineon Castle")
            self.assertFalse(readiness.ready)
            self.assertTrue(any("becklineon_guard_level_gate" in r for r in readiness.reasons))
        finally:
            brain.db.close()

    def test_relocate_zone_falls_back_to_travel_to_destination_for_cross_sea_ferry(self) -> None:
        clock = FakeClock()
        brain = self._make_brain(clock)
        try:
            rk_dock = brain.db.upsert_room(2282, "Harbor Pier", "Knat", visited=True)
            rk_isl = brain.db.upsert_room(50800, "Island Cove", "Lost Isle", visited=True)
            # Notice: NO direct walkable edge between 2282 and 50800 (requires ferry / cross-sea transport)
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=15,
                hp_cur=150,
                hp_max=150,
                mv_cur=200,
                mv_max=200,
                room_vnum=2282,
                room_key=rk_dock,
                room_title="Harbor Pier",
                room_area="Knat",
                position="standing",
                prompt_verified=1,
            )
            brain.db.set_kv("bootstrap_done", True)
            brain.db.set_kv("starter_bootstrap_done", True)

            async def fake_travel(*, destination_area=None, **_kwargs):
                self.assertEqual(destination_area, "Lost Isle")
                brain.db.update_character_vitals(
                    room_vnum=50800,
                    room_key=rk_isl,
                    room_title="Island Cove",
                    room_area="Lost Isle",
                )
                return {"arrived": True, "steps": 2}

            brain.mapper.travel_to_destination = fake_travel  # type: ignore[method-assign]

            class RelocatePlanner:
                def plan_next_task(self, _st):
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        target="Lost Isle",
                        reason="cross_sea_leveling",
                        metadata={"action": "relocate_zone"},
                    )

            brain.orchestrator.planner = RelocatePlanner()
            brain.login.state = LoginState.LOGGED_IN
            brain.kill_switch_active = False
            brain.orchestrator.start("#botstart")
            out = asyncio.run(brain.orchestrator.step_once())
            self.assertEqual(out["task"], "travel")
            self.assertEqual(brain.db.get_character_state()["room_area"], "Lost Isle")
        finally:
            brain.db.close()

    def test_bosses_readiness_warning_rate_limited(self) -> None:
        clock = FakeClock()
        brain = self._make_brain(clock)
        try:
            rk_lair = brain.db.upsert_room(500, "Shadow Throne", "Shadow Keep", visited=True)
            brain.db.upsert_mob(
                name="Lord Malakor",
                consider_text="Lord Malakor is a lot tougher than you (level 55).",
                mob_level=55,
            )
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=5,
                hp_cur=64,
                hp_max=64,
                room_vnum=500,
                room_key=rk_lair,
                room_area="Shadow Keep",
            )
            with self.assertLogs("dod_bosses", level="WARNING") as cm:
                r1 = brain.bosses.check_readiness("Lord Malakor", target_room_key=rk_lair)
                r2 = brain.bosses.check_readiness("Lord Malakor", target_room_key=rk_lair)
                clock.advance(5.0)
                r3 = brain.bosses.check_readiness("Lord Malakor", target_room_key=rk_lair)
            self.assertFalse(r1["ready"])
            self.assertFalse(r2["ready"])
            self.assertFalse(r3["ready"])
            self.assertEqual(len(cm.output), 1)
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()
