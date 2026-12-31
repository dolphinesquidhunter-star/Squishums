"""Deterministic unit & integration tests for Phase 2A Persistent Mob Combat Intelligence."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import (
    BotDatabase,
    compute_gear_band,
    compute_level_band,
    normalize_mob_identity,
)
from dod_bot_pkg.hunting import MAX_EXPLORATION_BONUS, HuntingManager
from dod_bot_pkg.run_analyzer import PERMANENT_TABLES, RunAnalyzer
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += float(sec)


def _noop_transport_factory():
    async def transport(_cmd: str) -> list[str]:
        return []

    return transport


class TestPhase2ACombatIntelligence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "phase2a.db"
        self.db = BotDatabase(self.db_path)
        # Personal combat history is fail-closed without a resolved identity.
        self.db.update_character_vitals(char_name="Kael", class_name="Warrior", level=10)
        self.mono = FakeClock(500.0)
        self.wall = FakeClock(1_760_000_000.0)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _make_stack(self, *, source: str = "live"):
        gate = CommandGate(self.db, _noop_transport_factory(), clock=self.mono)
        surv = SurvivalPlanner(self.db, gate, clock=self.mono, wall_clock=self.wall)
        bosses = BossEngine(self.db, gate, surv, clock=self.mono, wall_clock=self.wall)
        combat = CombatEngine(
            self.db,
            gate,
            surv,
            bosses=bosses,
            clock=self.mono,
            wall_clock=self.wall,
            default_observation_source=source,
        )
        hunting = HuntingManager(self.db, gate, bosses=bosses, combat=combat)
        return gate, surv, bosses, combat, hunting

    def test_encounter_persists_across_restart_and_survives_log_pruning(self) -> None:
        rk = self.db.upsert_room(100, "Training Yard", "Academy", visited=True)
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=8,
            hp_cur=140,
            hp_max=140,
            resource_type="mana",
            resource_cur=60,
            resource_max=60,
            room_key=rk,
            room_vnum=100,
            room_area="Academy",
        )
        self.db.upsert_equipped_gear(
            slot="wield",
            item_key="iron_longsword",
            item_name="an iron longsword",
            keyword="longsword",
            score=24.5,
        )
        self.db.set_kv("equipped_weapon_type", "slash")

        _, _, _, combat, _ = self._make_stack(source="live")
        combat.feed_line("Your slash wounds a goblin scout.")
        self.mono.advance(3.0)
        combat.feed_line("<140/140hp 60/60m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("a goblin scout's slash hits you.")
        self.mono.advance(3.0)
        combat.feed_line("<122/140hp 60/60m 100mv 100/1000 0 >[hurt]")
        combat.feed_line("a goblin scout is DEAD!!")
        combat.feed_line("You receive 180 experience points.")

        # Add extra combat_logs rows and prune combat_logs to 2
        for i in range(4):
            self.db.insert_combat_log(
                mob_name=f"rat_{i}",
                room_key=rk,
                room_vnum=100,
                area="Academy",
                actions=["kill rat"],
                damage_dealt_events=1,
                damage_taken=2,
                resource_type="mana",
                resource_used=0,
                resource_gained=0,
                time_to_kill_sec=2.0,
                rounds=1,
                xp_gained=10,
                result="victory",
            )
        analyzer = RunAnalyzer(self.db, clock=self.mono)
        analyzer.prune_transient_logs(caps={"combat_logs": 2})

        self.assertIn("mob_encounters", PERMANENT_TABLES)
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) AS c FROM combat_logs").fetchone()["c"], 2
        )

        # Simulate full process restart by closing and reopening DB
        self.db.close()
        self.db = BotDatabase(self.db_path)
        rows = self.db.get_mob_encounters("a goblin scout")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["norm_mob_name"], "goblin scout")
        self.assertEqual(row["outcome"], "victory")
        self.assertEqual(row["observation_source"], "live")
        self.assertEqual(row["player_level"], 8)
        self.assertEqual(row["player_max_hp"], 140)
        self.assertAlmostEqual(float(row["gear_score"]), 24.5, places=2)
        self.assertEqual(row["weapon_type"], "slash")
        self.assertEqual(row["equipped_count"], 1)
        self.assertEqual(row["level_band"], compute_level_band(8))
        self.assertEqual(row["gear_band"], compute_gear_band(24.5))
        self.assertAlmostEqual(float(row["duration_sec"]), 6.0, places=2)
        self.assertEqual(row["rounds"], 2)
        self.assertEqual(row["xp_gained"], 180)
        self.assertEqual(row["damage_taken"], 18)
        self.assertEqual(row["max_burst"], 18)
        self.assertAlmostEqual(float(row["avg_dpr"]), 9.0, places=2)
        self.assertAlmostEqual(float(row["utc_epoch"]), self.wall(), places=2)

    def test_all_five_outcomes_prompt_drop_disconnect_and_starter_prompt_safety(self) -> None:
        rk = self.db.upsert_room(200, "Arena", "Midgard", visited=True)
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=10,
            hp_cur=200,
            hp_max=200,
            room_key=rk,
            room_vnum=200,
            room_area="Midgard",
        )
        _, _, _, combat, _ = self._make_stack(source="replay")

        # 1. Victory via kill + non-starter out-of-combat prompt (no XP line -> xp_gained is None)
        combat.replay_lines(
            [
                "Your slash hits a moss spider.",
                "<200/200hp 50/50m 100mv 10/1000 0 >[excellent]",
                "a moss spider is DEAD!!",
                "[190/200hp 50/50m 100/100mv Room: <#200>]>",
            ]
        )
        self.assertIsNone(combat.active_fight)

        # 2. Flee outcome
        combat.replay_lines(
            [
                "Your slash hits a cave bear.",
                "<180/200hp 50/50m 100mv 10/1000 0 >[excellent]",
                "You flee from combat! You lose 15 experience points.",
            ]
        )
        self.assertIsNone(combat.active_fight)

        # 3. Death outcome
        combat.replay_lines(
            [
                "Your slash hits a dire wolf.",
                "<150/200hp 50/50m 100mv 10/1000 0 >[hurt]",
                "You have been KILLED!!",
            ]
        )
        self.assertIsNone(combat.active_fight)

        # 4. Unknown outcome when non-starter prompt drops in_combat 1 -> 0 without kill/flee
        self.db.update_character_vitals(hp_cur=150, hp_max=200, in_combat=0)
        combat.replay_lines(
            [
                "Your slash hits a mist wraith.",
                "<150/200hp 50/50m 100mv 10/1000 0 >[excellent]",
                "[145/200hp 50/50m 100/100mv Room: <#200>]>",
            ]
        )
        self.assertIsNone(combat.active_fight)

        # 5. Starter prompt mid-combat does NOT falsely finalize an ongoing fight
        combat.replay_lines(
            [
                "Your slash hits an academy dummy.",
                "<145/200hp 50/50m 100mv (day)>",
            ]
        )
        self.assertIsNotNone(combat.active_fight)
        combat.finalize_interrupted("test_end")

        # 6. Interrupted outcome via BotBrain mud_event unexpected_disconnect and engage_botstop
        cfg = BotConfig(db_path=str(self.tmp_dir / "brain_live.db"))
        brain = BotBrain(cfg, clock=self.mono, wall_clock=self.wall)
        try:
            brain.db.update_character_vitals(hp_cur=100, hp_max=100, level=5)
            brain.combat.feed_line("Your slash hits a bandit.")
            self.assertIsNotNone(brain.combat.active_fight)
            asyncio.run(
                brain._handle_bridge_message(
                    {"type": "mud_event", "event": "unexpected_disconnect"}
                )
            )
            self.assertIsNone(brain.combat.active_fight)

            brain.combat.feed_line("Your slash hits a cutpurse.")
            brain.engage_botstop("manual_stop")
            self.assertIsNone(brain.combat.active_fight)

            live_bandit = brain.db.get_mob_encounters("bandit")
            live_cutpurse = brain.db.get_mob_encounters("cutpurse")
            self.assertEqual(live_bandit[0]["outcome"], "interrupted")
            self.assertEqual(live_bandit[0]["observation_source"], "live")
            self.assertEqual(live_cutpurse[0]["outcome"], "interrupted")
        finally:
            brain.db.close()

        self.assertEqual(self.db.get_mob_encounters("moss spider")[0]["outcome"], "victory")
        self.assertIsNone(self.db.get_mob_encounters("moss spider")[0]["xp_gained"])
        self.assertEqual(self.db.get_mob_encounters("cave bear")[0]["outcome"], "flee")
        self.assertEqual(self.db.get_mob_encounters("dire wolf")[0]["outcome"], "death")
        self.assertEqual(self.db.get_mob_encounters("mist wraith")[0]["outcome"], "unknown")
        self.assertEqual(self.db.get_mob_encounters("academy dummy")[0]["outcome"], "interrupted")

    def test_missing_telemetry_stays_null_never_fabricated(self) -> None:
        # Fresh DB: uninspected gear, unknown level/max_hp, mid-fight kill without XP or prompts
        _, _, _, combat, _ = self._make_stack(source="live")
        combat.feed_line("a stray kobold is DEAD!!")
        combat.feed_line("[80/100hp 20/20m 90/90mv Room: <#10>]>" )

        rows = self.db.get_mob_encounters("stray kobold")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["outcome"], "victory")
        self.assertIsNone(r["xp_gained"])
        self.assertIsNone(r["duration_sec"])
        self.assertIsNone(r["rounds"])
        self.assertIsNone(r["damage_taken"])
        self.assertIsNone(r["max_burst"])
        self.assertIsNone(r["avg_dpr"])
        self.assertIsNone(r["round_damages_json"])
        self.assertIsNone(r["gear_score"])
        self.assertIsNone(r["equipped_count"])
        self.assertIsNone(r["player_level"])

        # Confirmed empty equipment only sets gear_score=0.0 when explicitly inspected empty
        self.db.set_kv("equipment_inspected_empty", True)
        gm = self.db.get_gear_metrics()
        self.assertEqual(gm["gear_score"], 0.0)
        self.assertEqual(gm["equipped_count"], 0)

    def test_identity_normalization_and_partial_isolation(self) -> None:
        self.assertEqual(normalize_mob_identity("(Red Aura) A Goblin Scout is standing here.")[0], "goblin scout")
        self.assertEqual(normalize_mob_identity("2.the goblin scout")[0], "goblin scout")
        self.assertNotEqual(normalize_mob_identity("goblin scout")[0], normalize_mob_identity("goblin shaman")[0])

        gen_name, is_partial, _ = normalize_mob_identity("mob")
        self.assertEqual(gen_name, "mob")
        self.assertTrue(is_partial)

        self.db.record_mob_encounter(mob_name="mob", outcome="death", utc_epoch=self.wall())
        self.db.record_mob_encounter(mob_name="goblin scout", outcome="victory", utc_epoch=self.wall(), xp_gained=120, duration_sec=4.0)

        self.assertEqual(len(self.db.get_mob_encounters("goblin scout")), 1)
        self.assertEqual(len(self.db.get_mob_encounters(include_partial=False)), 1)
        self.assertEqual(len(self.db.get_mob_encounters(include_partial=True)), 2)

    def test_level_and_gear_stratification_excludes_stale_low_power_losses(self) -> None:
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=3,
            hp_cur=45,
            hp_max=45,
        )
        # 5 bad losses while Level 3 and naked (gear_score=2.0)
        for _ in range(5):
            self.db.record_mob_encounter(
                mob_name="Shadow Stalker",
                outcome="death",
                utc_epoch=self.wall(),
                player_level=3,
                player_max_hp=45,
                gear_score=2.0,
                rounds=2,
                damage_taken=45,
                max_burst=40,
                avg_dpr=22.5,
            )
            self.wall.advance(600.0)

        _, _, bosses, _, _ = self._make_stack()
        danger_low = bosses.compute_mob_danger("Shadow Stalker")
        self.assertEqual(danger_low.deaths, 5)
        self.assertEqual(danger_low.expected_burst, 40)
        self.assertTrue(danger_low.is_boss_or_hard)

        # Level up to 16 and equip strong gear (gear_score=65.0)
        self.db.update_character_vitals(level=16, hp_cur=280, hp_max=280)
        self.db.upsert_equipped_gear(
            slot="wield", item_key="runed_blade", item_name="runed blade", keyword="blade", score=40.0
        )
        self.db.upsert_equipped_gear(
            slot="body", item_key="mithril_plate", item_name="mithril plate", keyword="plate", score=25.0
        )

        danger_high = bosses.compute_mob_danger("Shadow Stalker")
        self.assertEqual(danger_high.deaths, 0)
        self.assertEqual(danger_high.flees, 0)
        self.assertEqual(danger_high.lifetime_deaths, 5)
        self.assertEqual(danger_high.excluded_stale_encounters, 5)
        self.assertEqual(danger_high.expected_burst, 0)
        self.assertFalse(danger_high.is_boss_or_hard)

        # Verify mob_danger_stats was synchronized downward rather than stuck at stale MAX
        dstats = self.db.get_mob_danger_stats("Shadow Stalker")
        self.assertEqual(dstats["deaths"], 0)
        self.assertEqual(dstats["max_burst"], 0)

    def test_lifetime_vs_recency_and_outlier_resistance(self) -> None:
        self.db.update_character_vitals(char_name="Kael", level=15, hp_cur=240, hp_max=240)
        self.db.upsert_equipped_gear(
            slot="wield", item_key="steel_sword", item_name="steel sword", keyword="sword", score=35.0
        )

        # 1 old flee with an extreme outlier spike (110) 10 days ago
        self.db.record_mob_encounter(
            mob_name="Iron Golem",
            outcome="flee",
            utc_epoch=self.wall() - 10 * 86400.0,
            player_level=15,
            gear_score=35.0,
            rounds=3,
            damage_taken=140,
            max_burst=110,
            avg_dpr=46.7,
        )
        # Followed by 5 recent clean victories with bursts ~14-18
        for idx, b in enumerate((14, 16, 15, 18, 15)):
            self.db.record_mob_encounter(
                mob_name="Iron Golem",
                outcome="victory",
                utc_epoch=self.wall() - (5 - idx) * 60.0,
                player_level=15,
                gear_score=35.0,
                duration_sec=10.0,
                rounds=4,
                xp_gained=300,
                damage_taken=b * 2,
                max_burst=b,
                avg_dpr=b * 0.5,
            )

        prof = self.db.get_mob_combat_profile(
            "Iron Golem", player_level=15, gear_score=35.0, now_utc=self.wall()
        )
        comp = prof["comparable"]
        life = prof["lifetime"]
        self.assertEqual(life["flees"], 1)
        self.assertEqual(life["victories"], 5)
        self.assertGreater(comp["recency_weighted_win_rate"], comp["raw_win_rate"])
        self.assertEqual(comp["observed_max_burst"], 110)
        self.assertLess(comp["robust_burst"], 30)

        _, _, bosses, _, _ = self._make_stack()
        danger = bosses.compute_mob_danger("Iron Golem")
        self.assertEqual(danger.expected_burst, comp["robust_burst"])
        self.assertFalse(danger.is_boss_or_hard)

        # Confirm low-sample uncertainty smoothing: 1/1 loss doesn't equal 1.0 death rate
        self.db.record_mob_encounter(
            mob_name="Rare Mimic",
            outcome="death",
            utc_epoch=self.wall(),
            player_level=15,
            gear_score=35.0,
            rounds=2,
            damage_taken=60,
            max_burst=35,
        )
        d_one = bosses.compute_mob_danger("Rare Mimic")
        self.assertLess(d_one.smoothed_death_rate, 0.75)
        self.assertLess(d_one.confidence, 0.30)

    def test_hunting_ranking_and_bounded_exploration_never_bypasses_safety(self) -> None:
        rk = self.db.upsert_room(300, "Crossroads", "Wilds", visited=True)
        self.db.upsert_room_exit(from_room_key=rk, direction="south", to_room_key="301::Path::Wilds", verified=True)
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=12,
            hp_cur=200,
            hp_max=200,
            room_key=rk,
            room_vnum=300,
            room_area="Wilds",
        )
        self.db.upsert_equipped_gear(
            slot="wield", item_key="steel_blade", item_name="steel blade", keyword="blade", score=30.0
        )

        # Mob A: fast, safe, high XP/min (~1800 XP/min)
        for _ in range(4):
            self.db.record_mob_encounter(
                mob_name="a forest bandit",
                outcome="victory",
                utc_epoch=self.wall(),
                player_level=12,
                gear_score=30.0,
                duration_sec=10.0,
                xp_gained=300,
                rounds=3,
                damage_taken=12,
                max_burst=6,
            )
        # Mob B: slow & risky (~500 raw XP/min, 2 deaths, 1 win)
        for out in ("death", "death", "victory"):
            self.db.record_mob_encounter(
                mob_name="a bog troll",
                outcome=out,
                utc_epoch=self.wall(),
                player_level=12,
                gear_score=30.0,
                duration_sec=36.0 if out == "victory" else 12.0,
                xp_gained=300 if out == "victory" else None,
                rounds=6,
                damage_taken=120,
                max_burst=55,
            )
        # Mob C: untested safe mob ("a wild boar")
        # Mob D: excluded far-stronger mob ("an ancient wyrm")
        self.db.upsert_mob(
            name="an ancient wyrm",
            consider_text="an ancient wyrm would kill you easily!",
            mob_level=40,
        )

        _, _, _, _, hunting = self._make_stack()
        ev_bandit = hunting.evaluate_mob_value("a forest bandit", self.db.get_character_state(), room_key=rk)
        ev_troll = hunting.evaluate_mob_value("a bog troll", self.db.get_character_state(), room_key=rk)
        ev_boar = hunting.evaluate_mob_value("a wild boar", self.db.get_character_state(), room_key=rk)
        ev_wyrm = hunting.evaluate_mob_value("an ancient wyrm", self.db.get_character_state(), room_key=rk)

        self.assertEqual(ev_bandit["xp_source"], "measured")
        self.assertAlmostEqual(ev_bandit["measured_xp_per_min"], 1800.0, places=1)
        self.assertGreater(ev_bandit["survival_prob"], ev_troll["survival_prob"])
        self.assertGreater(ev_bandit["score"], ev_troll["score"])

        self.assertEqual(ev_boar["xp_source"], "untested")
        self.assertIsNone(ev_boar["measured_xp_per_min"])
        self.assertGreater(ev_boar["exploration_bonus"], 0.0)
        self.assertLessEqual(ev_boar["exploration_bonus"], MAX_EXPLORATION_BONUS)
        self.assertGreater(ev_bandit["score"], ev_boar["score"])

        self.assertTrue(ev_wyrm["safety_excluded"])
        self.assertEqual(ev_wyrm["exploration_bonus"], 0.0)
        self.assertEqual(ev_wyrm["score"], 0.0)

        # In room containing excluded wyrm + untested boar + slow troll -> picks untested safe boar cleanly!
        room_lines = [
            "Crossroads",
            "An ancient wyrm hovers here.",
            "A wild boar is standing here.",
            "Exits: south",
        ]
        pick = asyncio.run(
            hunting.pick_target(
                self.db.get_character_state(),
                room_lines=room_lines,
                confirm_consider=False,
            )
        )
        self.assertTrue(pick["found"])
        self.assertIn("wild boar", pick["mob_name"].lower())
        self.assertEqual(pick["xp_source"], "untested")

    def test_preexisting_db_migration_preserves_unknowns_and_is_idempotent(self) -> None:
        legacy_path = self.tmp_dir / "legacy.db"
        conn = sqlite3.connect(legacy_path)
        conn.executescript(
            """
            CREATE TABLE boss_fights (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                clock_ts REAL NOT NULL DEFAULT 0.0,
                mob_name TEXT NOT NULL,
                room_key TEXT,
                room_vnum INTEGER,
                area TEXT,
                mob_level INTEGER,
                round_damages_json TEXT NOT NULL DEFAULT '[]',
                max_burst INTEGER NOT NULL DEFAULT 0,
                avg_dpr REAL NOT NULL DEFAULT 0.0,
                special_attacks_json TEXT NOT NULL DEFAULT '[]',
                rounds INTEGER NOT NULL DEFAULT 0,
                outcome TEXT NOT NULL,
                loot_json TEXT NOT NULL DEFAULT '[]',
                consider_text TEXT,
                player_level INTEGER,
                player_max_hp INTEGER,
                gear_score REAL,
                notes TEXT
            );
            CREATE TABLE combat_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                mob_name TEXT NOT NULL,
                room_key TEXT,
                room_vnum INTEGER,
                area TEXT,
                actions_json TEXT NOT NULL DEFAULT '[]',
                damage_dealt_events INTEGER NOT NULL DEFAULT 0,
                damage_taken INTEGER NOT NULL DEFAULT 0,
                resource_type TEXT,
                resource_used INTEGER NOT NULL DEFAULT 0,
                resource_gained INTEGER NOT NULL DEFAULT 0,
                time_to_kill_sec REAL NOT NULL DEFAULT 0.0,
                rounds INTEGER NOT NULL DEFAULT 0,
                xp_gained INTEGER NOT NULL DEFAULT 0,
                result TEXT NOT NULL,
                notes TEXT
            );
            """
        )
        iso1 = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc).isoformat()
        iso2 = datetime(2026, 5, 1, 13, 0, 0, tzinfo=timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO boss_fights (ts, clock_ts, mob_name, rounds, max_burst, avg_dpr, outcome, player_level)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (iso1, 42_000.0, "a legacy ogre", 0, 0, 0.0, "fled", 10),
        )
        conn.execute(
            """
            INSERT INTO combat_logs (ts, mob_name, damage_taken, time_to_kill_sec, rounds, xp_gained, result)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (iso2, "a legacy slime", 0, 5.0, 2, 150, "victory"),
        )
        conn.commit()
        conn.close()

        db1 = BotDatabase(legacy_path)
        try:
            # Legacy rows without a character identity are preserved but never exposed
            # as personal combat guidance until their provenance can be resolved.
            self.assertEqual(db1.get_mob_encounters("a legacy ogre"), [])
            self.assertEqual(db1.get_mob_encounters("a legacy slime"), [])
            ogres = db1.conn.execute(
                "SELECT * FROM mob_encounters WHERE LOWER(mob_name) = ?",
                ("a legacy ogre",),
            ).fetchall()
            slimes = db1.conn.execute(
                "SELECT * FROM mob_encounters WHERE LOWER(mob_name) = ?",
                ("a legacy slime",),
            ).fetchall()
            self.assertEqual(len(ogres), 1)
            self.assertEqual(ogres[0]["outcome"], "flee")
            self.assertEqual(ogres[0]["observation_source"], "legacy_migration")
            self.assertGreaterEqual(float(ogres[0]["utc_epoch"]), 1_700_000_000.0)
            # Zero legacy placeholders when rounds=0 -> converted to NULL, never fabricated 0
            self.assertIsNone(ogres[0]["rounds"])
            self.assertIsNone(ogres[0]["max_burst"])
            self.assertIsNone(ogres[0]["avg_dpr"])
            self.assertIsNone(ogres[0]["xp_gained"])

            self.assertEqual(len(slimes), 1)
            self.assertEqual(slimes[0]["outcome"], "victory")
            self.assertEqual(slimes[0]["xp_gained"], 150)
            self.assertAlmostEqual(float(slimes[0]["duration_sec"]), 5.0, places=2)
        finally:
            db1.close()

        # Reopening must be idempotent (no duplicate migrations)
        db2 = BotDatabase(legacy_path)
        try:
            self.assertEqual(len(db2.get_mob_encounters("a legacy ogre")), 1)
            self.assertEqual(len(db2.get_mob_encounters("a legacy slime")), 1)
        finally:
            db2.close()


if __name__ == "__main__":
    unittest.main()
