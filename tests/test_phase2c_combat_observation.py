"""Deterministic unit & integration tests for Phase 2C Combat Round Observation & Damage Attribution."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.parser import StreamParser, classify_combat_event
from dod_bot_pkg.run_analyzer import PERMANENT_TABLES, RunAnalyzer, _TRANSIENT_LOG_TABLES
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


class TestPhase2CCombatObservation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "phase2c.db"
        self.db = BotDatabase(self.db_path)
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
        analyzer = RunAnalyzer(self.db, clock=self.mono)
        return gate, surv, bosses, combat, analyzer

    def _setup_fighter(self, *, level: int = 10, hp_cur: int = 150, hp_max: int = 150) -> str:
        rk = self.db.upsert_room(200, "Training Ring", "Academy", visited=True)
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=level,
            hp_cur=hp_cur,
            hp_max=hp_max,
            resource_type="mana",
            resource_cur=80,
            resource_max=80,
            room_key=rk,
            room_vnum=200,
            room_area="Academy",
        )
        return rk

    def test_01_all_combat_event_categories_and_provenance(self) -> None:
        parser = StreamParser()
        cases = [
            ("Your slash wounds a goblin scout.", "player_damage_dealt", False, None),
            ("Your slash barely scratches a skeleton warrior.", "player_damage_dealt", False, None),
            ("Your cleave **** SMITES **** a troll for 42 damage!", "player_damage_dealt", True, 42),
            ("You bash a goblin scout hard!", "player_damage_dealt", False, None),
            ("a goblin scout's claw hits you.", "player_damage_received", False, None),
            ("a goblin scout's slash hits you for 24 damage.", "player_damage_received", True, 24),
            ("Your light wounds mend and your pain ebbs slightly.", "healing", False, None),
            ("You heal yourself for 35 hp.", "healing", True, 35),
            ("Your body regenerates 12 hit points.", "regeneration", True, 12),
            ("The poison burns in your veins for 14 damage.", "dot_damage", True, 14),
            ("You miss a goblin scout.", "miss", False, None),
            ("You dodge a goblin scout's attack.", "dodge", False, None),
            ("You parry a goblin scout's thrust.", "parry", False, None),
            ("You block a goblin scout's strike with your shield.", "block", False, None),
            ("An iron golem is immune to fire.", "save_or_resist", False, None),
            ("You lost your concentration!", "spell_or_skill_failure", False, None),
            ("You feel righteous.", "affect_applied", False, None),
            ("Your armor spell wears off.", "affect_removed", False, None),
            ("a goblin scout is DEAD!!", "combat_termination", False, None),
            ("You flee head over heels!", "combat_termination", False, None),
            ("You have been KILLED!!", "combat_termination", False, None),
        ]
        for line, expected_cat, expect_known, expect_amt in cases:
            evts = parser.feed_line(f"\x1b[31m{line}\x1b[0m")
            self.assertEqual(len(evts), 1, f"Failed to parse single event for: {line}")
            info = classify_combat_event(evts[0], in_combat=True)
            self.assertEqual(info["category"], expected_cat, f"Wrong category for {line}: {info}")
            self.assertEqual(info["amount_known"], expect_known, f"Wrong amount_known for {line}")
            self.assertEqual(info["amount"], expect_amt, f"Wrong amount for {line}")
            self.assertIn("\x1b[31m", evts[0].raw_ansi)
            self.assertEqual(evts[0].plain.strip(), line)

        # Non-combat copula statements must NOT become combat hits
        for non_combat in (
            "Your stamina is drained.",
            "Your mind is completely blank.",
        ):
            evts = parser.feed_line(non_combat)
            info = classify_combat_event(evts[0], in_combat=False)
            self.assertNotEqual(info["category"], "player_damage_dealt")
            self.assertNotEqual(info["category"], "player_damage_received")

    def test_02_unknown_text_preserved_verbatim_in_brain_and_round_events(self) -> None:
        self._setup_fighter(hp_cur=140, hp_max=140)
        cfg = BotConfig(db_path=self.db_path)
        brain = BotBrain(cfg, clock=self.mono)
        try:
            brain.login.state = LoginState.LOGGED_IN
            brain.on_incoming_line("Your slash wounds a goblin scout.", "Your slash wounds a goblin scout.")
            unknown_raw = "\x1b[35mThe goblin scout spits a strange arcane sigil at your boots!\x1b[0m"
            unknown_plain = "The goblin scout spits a strange arcane sigil at your boots!"
            brain.on_incoming_line(unknown_raw, unknown_plain)
            brain.on_incoming_line(
                "<135/140hp 80/80m 100mv 100/1000 0 >[excellent]",
                "<135/140hp 80/80m 100mv 100/1000 0 >[excellent]",
                is_prompt_hint=True,
            )
            brain.on_incoming_line("a goblin scout is DEAD!!", "a goblin scout is DEAD!!")
            brain.on_incoming_line("You receive 150 experience points.", "You receive 150 experience points.")

            encs = self.db.get_mob_encounters("a goblin scout")
            self.assertEqual(len(encs), 1)
            events = self.db.get_combat_round_events(encounter_id=encs[0]["id"])
            unknown_evts = [e for e in events if e["category"] == "unknown"]
            self.assertEqual(len(unknown_evts), 1)
            self.assertEqual(unknown_evts[0]["raw_ansi"], unknown_raw)
            self.assertEqual(unknown_evts[0]["plain_text"], unknown_plain)
            self.assertEqual(unknown_evts[0]["observation_source"], "live")

            unknown_query = self.db.get_unknown_combat_round_events()
            self.assertEqual(len(unknown_query), 1)
            self.assertEqual(unknown_query[0]["plain_text"], unknown_plain)

            # Unknown lines table has exactly one entry (no double logging)
            row = self.db.conn.execute(
                "SELECT seen_count, context_mode FROM unknown_lines WHERE plain_text = ?",
                (unknown_plain,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(int(row["seen_count"]), 1)
            self.assertEqual(row["context_mode"], "combat")

            # Post-kill OOC prompt transitions character state cleanly out of combat
            brain.on_incoming_line(
                "[135/140hp 80/80m 100/100mv Room:<#200>]>",
                "[135/140hp 80/80m 100/100mv Room:<#200>]>",
                is_prompt_hint=True,
            )

            # Structured query capture while OOC must NOT emit false combat_* events
            from dod_bot_pkg.brain import _PendingCapture

            brain._pending_capture = _PendingCapture(command="score")
            brain.on_incoming_line("Your light wounds mend and your pain ebbs slightly.", "Your light wounds mend and your pain ebbs slightly.")
            brain._pending_capture = None
            raw_last = self.db.conn.execute(
                "SELECT parsed_kind FROM raw_logs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(raw_last["parsed_kind"], "command_output")
        finally:
            brain.db.close()

    def test_03_numeric_vs_non_numeric_and_starter_prompt_never_fabricates_hp_max(self) -> None:
        rk = self.db.upsert_room(1, "Mud School", "Academy", visited=True)
        self.db.update_character_vitals(
            char_name="Novice",
            class_name="Mage",
            level=1,
            hp_cur=28,
            hp_max=None,
            resource_type="mana",
            resource_cur=100,
            resource_max=None,
            room_key=rk,
            room_vnum=1,
            room_area="Academy",
        )
        _, _, _, combat, _ = self._make_stack()
        combat.feed_line("Your punch hits a practice dummy.")
        self.mono.advance(2.0)
        combat.feed_line("<28hp 100m 100mv (Day)>")
        combat.feed_line("a practice dummy's pound hits you.")
        self.mono.advance(2.0)
        combat.feed_line("<22hp 100m 100mv (Day)>")
        combat.feed_line("a practice dummy is DEAD!!")
        combat.feed_line("You receive 50 experience points.")

        encs = self.db.get_mob_encounters("a practice dummy")
        self.assertEqual(len(encs), 1)
        enc = encs[0]
        self.assertIsNone(enc["player_max_hp"])
        self.assertEqual(enc["clean_damage_taken"], 6)
        rounds = self.db.get_combat_rounds(encounter_id=enc["id"])
        self.assertGreaterEqual(len(rounds), 2)
        for rd in rounds:
            self.assertIsNone(rd["hp_max"])
        evts = self.db.get_combat_round_events(encounter_id=enc["id"])
        hit_evt = [e for e in evts if e["category"] == "player_damage_received"][0]
        self.assertIsNone(hit_evt["amount"])
        self.assertEqual(int(hit_evt["amount_known"]), 0)

    def test_04_multi_opponent_and_midfight_add_marked_confounded(self) -> None:
        self._setup_fighter(hp_cur=150, hp_max=150)
        _, _, _, combat, _ = self._make_stack()

        # Round 1: clean 1v1
        combat.feed_line("Your slash wounds a goblin scout.")
        self.mono.advance(2.0)
        combat.feed_line("<150/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("a goblin scout's slash hits you.")
        self.mono.advance(2.0)
        combat.feed_line("<135/150hp 80/80m 100mv 100/1000 0 >[hurt]")

        # Round 2: mid-fight add arrives & hits too
        combat.feed_line("an orc grunt arrives from the east.")
        combat.feed_line("a goblin scout's slash wounds you.")
        combat.feed_line("an orc grunt's cleave mauls you.")
        self.mono.advance(2.0)
        combat.feed_line("<95/150hp 80/80m 100mv 100/1000 0 >[wounded]")
        combat.feed_line("a goblin scout is DEAD!!")
        combat.feed_line("an orc grunt is DEAD!!")
        combat.feed_line("You receive 250 experience points.")

        encs = self.db.get_mob_encounters("a goblin scout")
        self.assertEqual(len(encs), 1)
        enc = encs[0]
        self.assertEqual(int(enc["multi_opponent_observed"]), 1)
        self.assertGreaterEqual(int(enc["clean_rounds_count"]), 1)
        self.assertGreaterEqual(int(enc["confounded_rounds_count"]), 1)
        self.assertEqual(enc["measurement_confidence"], "partial")
        # Round 1 damage (15) is clean; Round 2 damage (40) is excluded from clean metrics
        self.assertEqual(enc["clean_max_burst"], 15)
        self.assertEqual(enc["clean_damage_taken"], 15)

        rounds = self.db.get_combat_rounds(encounter_id=enc["id"])
        conf_rds = [r for r in rounds if int(r["confounded"]) == 1]
        self.assertGreaterEqual(len(conf_rds), 1)
        self.assertIn("multiple_opponents", conf_rds[0]["confound_reasons_json"])
        self.assertIsNone(conf_rds[0]["clean_incoming_dmg"])
        self.assertEqual(conf_rds[0]["attribution_confidence"], "ambiguous")

        # Per-event actor attribution still preserved
        evts = self.db.get_combat_round_events(encounter_id=enc["id"])
        incoming = [e for e in evts if e["category"] == "player_damage_received"]
        actors = {e["actor"] for e in incoming}
        self.assertTrue(any("goblin scout" in (a or "").lower() for a in actors))
        self.assertTrue(any("orc grunt" in (a or "").lower() for a in actors))

    def test_05_encounter_and_round_boundaries_isolated_across_fights(self) -> None:
        self._setup_fighter(hp_cur=150, hp_max=150)
        _, _, _, combat, _ = self._make_stack()

        # Fight 1
        combat.feed_line("Your slash hits a giant rat.")
        self.mono.advance(2.0)
        combat.feed_line("<150/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("a giant rat's bite hits you.")
        self.mono.advance(2.0)
        combat.feed_line("<142/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("a giant rat is DEAD!!")
        combat.feed_line("You receive 60 experience points.")

        # Fight 2
        self.mono.advance(5.0)
        combat.feed_line("Your slash wounds an orc warrior.")
        self.mono.advance(2.0)
        combat.feed_line("<142/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("an orc warrior's smash mauls you.")
        self.mono.advance(2.0)
        combat.feed_line("<112/150hp 80/80m 100mv 100/1000 0 >[hurt]")
        combat.feed_line("an orc warrior is DEAD!!")
        combat.feed_line("You receive 180 experience points.")

        rat_encs = self.db.get_mob_encounters("a giant rat")
        orc_encs = self.db.get_mob_encounters("an orc warrior")
        self.assertEqual(len(rat_encs), 1)
        self.assertEqual(len(orc_encs), 1)
        self.assertNotEqual(rat_encs[0]["encounter_uid"], orc_encs[0]["encounter_uid"])
        self.assertEqual(rat_encs[0]["clean_max_burst"], 8)
        self.assertEqual(orc_encs[0]["clean_max_burst"], 30)

        rat_evts = self.db.get_combat_round_events(encounter_id=rat_encs[0]["id"])
        orc_evts = self.db.get_combat_round_events(encounter_id=orc_encs[0]["id"])
        self.assertFalse(any("orc" in (e["plain_text"] or "").lower() for e in rat_evts))
        self.assertFalse(any("rat" in (e["plain_text"] or "").lower() for e in orc_evts))

    def test_06_post_kill_loot_and_ooc_prompt_do_not_corrupt_round_burst(self) -> None:
        self._setup_fighter(hp_cur=150, hp_max=150)
        _, _, _, combat, _ = self._make_stack()

        combat.feed_line("Your slash wounds a goblin scout.")
        self.mono.advance(2.0)
        combat.feed_line("<150/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("a goblin scout's slash hits you.")
        self.mono.advance(2.0)
        combat.feed_line("<138/150hp 80/80m 100mv 100/1000 0 >[hurt]")
        combat.feed_line("a goblin scout is DEAD!!")
        combat.feed_line("You hear a goblin scout's death cry.")
        combat.feed_line("You receive 120 experience points.")
        # Corpse loot immediately after XP
        combat.feed_line("The corpse of a goblin scout holds: a rusty dagger.")
        combat.feed_line("You get a rusty dagger from the corpse of a goblin scout.")
        # Next OOC prompt (with HP unchanged or regenerated) must not create another fight/round
        combat.feed_line("[140/150hp 80/80m 100/100mv Room:<#200>]>", is_prompt_hint=True)

        self.assertIsNone(combat.active_fight)
        encs = self.db.get_mob_encounters("a goblin scout")
        self.assertEqual(len(encs), 1)
        self.assertEqual(encs[0]["clean_max_burst"], 12)
        evts = self.db.get_combat_round_events(encounter_id=encs[0]["id"])
        post_kill = [e for e in evts if int(e["post_kill_window"]) == 1]
        self.assertGreaterEqual(len(post_kill), 3)
        self.assertTrue(any("rusty dagger" in (e["plain_text"] or "") for e in post_kill))

    def test_07_healing_and_regeneration_separated_and_ooc_ignored(self) -> None:
        self._setup_fighter(hp_cur=120, hp_max=150)
        _, _, _, combat, _ = self._make_stack()

        # OOC heal/regen never starts a fake fight
        combat.feed_line("Your light wounds mend and your pain ebbs slightly.")
        combat.feed_line("You feel regenerated.")
        self.assertIsNone(combat.active_fight)

        # In-fight non-numeric hit + heal in round 1 => confounded with heal_present
        combat.feed_line("Your slash hits a cave spider.")
        self.mono.advance(2.0)
        combat.feed_line("<120/150hp 80/80m 100mv 100/1000 0 >[hurt]")
        combat.feed_line("a cave spider's bite wounds you.")
        combat.feed_line("Your light wounds mend and your pain ebbs slightly.")
        self.mono.advance(2.0)
        combat.feed_line("<132/150hp 70/80m 100mv 100/1000 0 >[excellent]")

        # Round 2: non-numeric hit + regen => confounded with regen_observed
        combat.feed_line("a cave spider's bite hits you.")
        combat.feed_line("Your body regenerates 5 hit points.")
        self.mono.advance(2.0)
        combat.feed_line("<127/150hp 72/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("a cave spider is DEAD!!")
        combat.feed_line("You receive 95 experience points.")

        encs = self.db.get_mob_encounters("a cave spider")
        self.assertEqual(len(encs), 1)
        enc = encs[0]
        self.assertEqual(int(enc["healing_observed"]), 1)
        self.assertEqual(int(enc["regen_observed"]), 1)
        self.assertEqual(enc["measurement_confidence"], "confounded")
        self.assertIsNone(enc["clean_max_burst"])
        rounds = self.db.get_combat_rounds(encounter_id=enc["id"])
        reasons_all = " ".join(r["confound_reasons_json"] for r in rounds)
        self.assertIn("heal_present", reasons_all)
        self.assertIn("regen_observed", reasons_all)

    def test_08_dot_damage_separated_when_isolated_and_confounded_on_overlap(self) -> None:
        self._setup_fighter(hp_cur=150, hp_max=150)
        _, _, _, combat, _ = self._make_stack()

        combat.feed_line("Your slash wounds a swamp snake.")
        self.mono.advance(2.0)
        combat.feed_line("<150/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        # Round 1: isolated DoT tick only (no snake melee hit!) => clean_incoming_dmg = 0, dot = 14
        combat.feed_line("The poison burns in your veins for 14 damage.")
        self.mono.advance(2.0)
        combat.feed_line("<136/150hp 80/80m 100mv 100/1000 0 >[excellent]")

        # Round 2: non-numeric snake bite + non-numeric DoT tick => confounded (dot_present)
        combat.feed_line("a swamp snake's bite hits you.")
        combat.feed_line("You shiver and suffer from poison.")
        self.mono.advance(2.0)
        combat.feed_line("<114/150hp 80/80m 100mv 100/1000 0 >[hurt]")
        combat.feed_line("a swamp snake is DEAD!!")
        combat.feed_line("You receive 110 experience points.")

        encs = self.db.get_mob_encounters("a swamp snake")
        self.assertEqual(len(encs), 1)
        enc = encs[0]
        self.assertEqual(int(enc["dot_damage_observed"]), 1)
        rounds = self.db.get_combat_rounds(encounter_id=enc["id"])
        dot_only = [r for r in rounds if (r.get("explicit_dot_dmg") or 0) == 14]
        self.assertEqual(len(dot_only), 1)
        self.assertEqual(int(dot_only[0]["confounded"]), 0)
        self.assertEqual(dot_only[0]["clean_incoming_dmg"], 0)

        overlap = [r for r in rounds if "dot_present" in r["confound_reasons_json"]]
        self.assertEqual(len(overlap), 1)
        self.assertEqual(int(overlap[0]["confounded"]), 1)
        self.assertIsNone(overlap[0]["clean_incoming_dmg"])

    def test_09_unexplained_hp_drop_flagged_ambiguous_and_confounded(self) -> None:
        self._setup_fighter(hp_cur=150, hp_max=150)
        _, _, _, combat, _ = self._make_stack()

        combat.feed_line("Your slash wounds a shadowy stalker.")
        self.mono.advance(2.0)
        combat.feed_line("<150/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        # Prompt HP drops by 35 without any observed incoming hit line!
        self.mono.advance(2.0)
        combat.feed_line("<115/150hp 80/80m 100mv 100/1000 0 >[hurt]")
        combat.feed_line("a shadowy stalker is DEAD!!")
        combat.feed_line("You receive 130 experience points.")

        encs = self.db.get_mob_encounters("a shadowy stalker")
        self.assertEqual(len(encs), 1)
        rounds = self.db.get_combat_rounds(encounter_id=encs[0]["id"])
        unexp = [r for r in rounds if "unexplained_hp_drop" in r["confound_reasons_json"]]
        self.assertEqual(len(unexp), 1)
        self.assertEqual(int(unexp[0]["confounded"]), 1)
        self.assertEqual(unexp[0]["attribution_confidence"], "ambiguous")
        self.assertIsNone(unexp[0]["clean_incoming_dmg"])

    def test_10_persistence_survives_restart_and_transient_log_pruning(self) -> None:
        self.assertIn("combat_rounds", PERMANENT_TABLES)
        self.assertIn("combat_round_events", PERMANENT_TABLES)
        self.assertIn("combat_events", _TRANSIENT_LOG_TABLES)
        self.assertIn("combat_logs", _TRANSIENT_LOG_TABLES)

        self._setup_fighter(hp_cur=150, hp_max=150)
        _, _, _, combat, analyzer = self._make_stack()

        combat.feed_line("Your slash wounds a cave beetle.")
        self.mono.advance(2.0)
        combat.feed_line("<150/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("a cave beetle's bite hits you.")
        self.mono.advance(2.0)
        combat.feed_line("<139/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("a cave beetle is DEAD!!")
        combat.feed_line("You receive 75 experience points.")

        # Seed extra transient combat_events & combat_logs then prune aggressively
        for i in range(5):
            self.db.log_combat_event("outgoing", f"You hit rat {i}", actor="player", target=f"rat {i}")
            self.db.insert_combat_log(
                mob_name=f"rat {i}",
                room_key="200::Training Ring::Academy",
                room_vnum=200,
                area="Academy",
                actions=["kill rat"],
                damage_dealt_events=1,
                damage_taken=5,
                resource_type="mana",
                resource_used=0,
                resource_gained=0,
                xp_gained=10,
                rounds=1,
                time_to_kill_sec=2.0,
                result="victory",
            )
        analyzer.prune_transient_logs({"combat_events": 1, "combat_logs": 1})

        # Reopen DB cleanly
        self.db.close()
        self.db = BotDatabase(self.db_path)

        encs = self.db.get_mob_encounters("a cave beetle")
        self.assertEqual(len(encs), 1)
        rounds = self.db.get_combat_rounds(encounter_id=encs[0]["id"])
        events = self.db.get_combat_round_events(encounter_id=encs[0]["id"])
        self.assertGreaterEqual(len(rounds), 2)
        self.assertGreaterEqual(len(events), 4)
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) AS c FROM combat_events").fetchone()["c"],
            1,
        )

    def test_11_clean_telemetry_excludes_confounded_burst_from_danger_and_rest(self) -> None:
        self._setup_fighter(hp_cur=150, hp_max=150)
        _, surv, bosses, combat, _ = self._make_stack()

        # Fight 1: clean 1v1 against an armored troll (14 burst, 14 total dmg)
        combat.feed_line("Your slash wounds an armored troll.")
        self.mono.advance(2.0)
        combat.feed_line("<150/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("an armored troll's smash hits you.")
        self.mono.advance(2.0)
        combat.feed_line("<136/150hp 80/80m 100mv 100/1000 0 >[hurt]")
        combat.feed_line("an armored troll is DEAD!!")
        combat.feed_line("You receive 200 experience points.")

        # Fight 2: confounded multi-opponent spike (90 HP drop while fighting 2 mobs + heal)
        self.db.update_character_vitals(hp_cur=150, hp_max=150)
        combat.feed_line("Your slash wounds an armored troll.")
        self.mono.advance(2.0)
        combat.feed_line("<150/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        combat.feed_line("a bog hag arrives from the north.")
        combat.feed_line("an armored troll's smash mauls you.")
        combat.feed_line("a bog hag's claw decimates you.")
        combat.feed_line("Your light wounds mend and your pain ebbs slightly.")
        self.mono.advance(2.0)
        combat.feed_line("<60/150hp 70/80m 100mv 100/1000 0 >[awful]")
        combat.feed_line("a bog hag is DEAD!!")
        combat.feed_line("an armored troll is DEAD!!")
        combat.feed_line("You receive 400 experience points.")

        profile = self.db.get_mob_combat_profile("an armored troll", now_utc=self.wall())
        comp = profile["comparable"]
        self.assertEqual(comp["robust_burst"], 14)
        self.assertEqual(comp["clean_burst_sample_count"], 1)
        self.assertEqual(comp["confounded_burst_sample_count"], 1)
        self.assertEqual(comp["burst_measurement_confidence"], "mixed")

        danger = bosses.compute_mob_danger("an armored troll")
        self.assertEqual(danger.expected_burst, 14)
        self.assertEqual(danger.clean_burst_sample_count, 1)
        self.assertEqual(danger.confounded_burst_sample_count, 1)
        self.assertEqual(danger.burst_measurement_confidence, "mixed")

        # Rest threshold uses clean_damage_taken=14 -> floor 40% of 150 = 60, NOT confounded 90!
        self.db.update_character_vitals(hp_cur=90, hp_max=150)
        plan = surv.compute_rest_threshold(target_mob="an armored troll")
        self.assertEqual(plan["target_hp"], 60)
        self.assertFalse(plan["needs_rest"])

        # Mob with ONLY confounded encounters must NOT expose confounded burst or fallback to confounded combat_logs
        self.db.update_character_vitals(hp_cur=150, hp_max=150)
        combat.feed_line("Your slash hits a mire beast.")
        self.mono.advance(2.0)
        combat.feed_line("<150/150hp 80/80m 100mv 100/1000 0 >[excellent]")
        self.mono.advance(2.0)
        combat.feed_line("<55/150hp 80/80m 100mv 100/1000 0 >[awful]")  # unexplained 95 drop
        combat.feed_line("a mire beast is DEAD!!")
        combat.feed_line("You receive 150 experience points.")

        mire_danger = bosses.compute_mob_danger("a mire beast")
        self.assertEqual(mire_danger.expected_burst, 0)
        self.assertEqual(mire_danger.confounded_burst_sample_count, 1)
        self.assertEqual(mire_danger.burst_measurement_confidence, "confounded")

        mire_rest = surv.compute_rest_threshold(target_mob="a mire beast")
        self.assertEqual(mire_rest["target_hp"], int(150 * 0.55))  # default safe fallback, not 95*1.4=133!

    def test_rest_threshold_ignores_other_characters_area_and_mob_history(self) -> None:
        self._setup_fighter(hp_cur=150, hp_max=150)
        _, surv, _, _, _ = self._make_stack()
        before = surv.compute_rest_threshold()

        # A second character has unusually high incoming damage and resource
        # consumption in the same area. It must not raise Kael's personal rest
        # thresholds when he has no matching encounters of his own.
        self.db.switch_active_character_snapshot("Other")
        self.db.update_character_vitals(
            char_name="Other", class_name="Mage", level=30,
            hp_cur=300, hp_max=300, room_area="Academy",
        )
        self.db.record_mob_encounter(
            mob_name="a brutal giant", outcome="victory", player_level=30,
            damage_taken=120, max_burst=120, clean_damage_taken=120,
            clean_max_burst=120, measurement_confidence="clean", area="Academy",
        )
        self.db.insert_combat_log(
            mob_name="a brutal giant", room_key=None, room_vnum=None, area="Academy",
            actions=["kill giant"], damage_dealt_events=1, damage_taken=120,
            resource_type="mana", resource_used=70, resource_gained=0,
            time_to_kill_sec=10.0, rounds=4, xp_gained=900, result="victory",
        )

        self.db.switch_active_character_snapshot("Kael")
        self.db.update_character_vitals(char_name="Kael", class_name="Warrior", level=10)
        after = surv.compute_rest_threshold()
        self.assertEqual(after["target_hp"], before["target_hp"])
        self.assertEqual(after["target_res"], before["target_res"])

    def test_12_backward_compatibility_with_pre2c_legacy_mob_encounters(self) -> None:
        legacy_path = self.tmp_dir / "legacy_pre2c.db"
        conn = sqlite3.connect(legacy_path)
        conn.execute(
            """
            CREATE TABLE mob_encounters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                utc_epoch REAL NOT NULL,
                mob_name TEXT NOT NULL,
                norm_mob_name TEXT NOT NULL,
                mob_keywords_json TEXT NOT NULL DEFAULT '[]',
                is_partial_identity INTEGER NOT NULL DEFAULT 0,
                outcome TEXT NOT NULL,
                observation_source TEXT NOT NULL DEFAULT 'live',
                player_level INTEGER,
                player_max_hp INTEGER,
                gear_score REAL,
                weapon_type TEXT,
                equipped_count INTEGER,
                level_band TEXT NOT NULL DEFAULT 'unknown',
                gear_band TEXT NOT NULL DEFAULT 'unknown',
                duration_sec REAL,
                rounds INTEGER,
                xp_gained INTEGER,
                damage_taken INTEGER,
                max_burst INTEGER,
                avg_dpr REAL,
                round_damages_json TEXT,
                special_attacks_json TEXT NOT NULL DEFAULT '[]',
                mob_level INTEGER,
                consider_text TEXT,
                room_key TEXT,
                room_vnum INTEGER,
                area TEXT,
                notes TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO mob_encounters
            (ts, utc_epoch, mob_name, norm_mob_name, mob_keywords_json, is_partial_identity,
             outcome, observation_source, player_level, player_max_hp, gear_score,
             duration_sec, rounds, xp_gained, damage_taken, max_burst, avg_dpr)
            VALUES (?, ?, ?, ?, '["goblin"]', 0, 'victory', 'live', 10, 150, 20.0,
                    6.0, 2, 120, 45, 25, 22.5)
            """,
            ("2026-10-01T00:00:00+00:00", 1_760_000_000.0, "a goblin guard", "goblin guard"),
        )
        conn.commit()
        conn.close()

        legacy_db = BotDatabase(legacy_path)
        try:
            rk = legacy_db.upsert_room(10, "Gate", "Outpost", visited=True)
            legacy_db.update_character_vitals(
                char_name="Kael",
                class_name="Warrior",
                level=10,
                hp_cur=120,
                hp_max=150,
                room_key=rk,
                room_vnum=10,
                room_area="Outpost",
            )
            gate = CommandGate(legacy_db, _noop_transport_factory(), clock=self.mono)
            surv = SurvivalPlanner(legacy_db, gate, clock=self.mono, wall_clock=self.wall)
            bosses = BossEngine(legacy_db, gate, surv, clock=self.mono, wall_clock=self.wall)

            profile = legacy_db.get_mob_combat_profile("a goblin guard", now_utc=self.wall())
            comp = profile["comparable"]
            # Legacy observations without character provenance are retained but
            # must not be attributed to Kael for personal combat-risk guidance.
            self.assertIsNone(comp["robust_burst"])
            self.assertIsNone(comp["avg_damage_taken"])
            self.assertNotEqual(comp["burst_measurement_confidence"], "legacy")

            danger = bosses.compute_mob_danger("a goblin guard")
            self.assertIsNone(danger.expected_burst)
            self.assertNotEqual(danger.burst_measurement_confidence, "legacy")

            plan = surv.compute_rest_threshold(target_mob="a goblin guard")
            # Without attributable legacy evidence, use the conservative default.
            self.assertGreaterEqual(plan["target_hp"], 60)
        finally:
            legacy_db.close()


if __name__ == "__main__":
    unittest.main()
