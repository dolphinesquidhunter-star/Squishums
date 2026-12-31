import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from dod_bot_pkg.combat import CombatActionSpec, CombatConfig, CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class TestCombatEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BotDatabase(Path(self.tmp.name) / "combat.db")
        self.clock = FakeClock()
        self.room_key = self.db.upsert_room(2100, "Sunken Marsh", "Sunken Fen")
        self.db.update_character_vitals(
            char_name="Kael",
            race="Demon",
            class_name="Demon",
            level=30,
            hp_cur=1000,
            hp_max=1000,
            resource_type="bp",
            resource_cur=100,
            resource_max=100,
            alignment=-800,
            room_vnum=2100,
            room_title="Sunken Marsh",
            room_area="Sunken Fen",
            room_key=self.room_key,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_repeat_xp_penalty_baseline_is_character_class_and_level_scoped(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        engine = CombatEngine(self.db, gate, surv, clock=self.clock)
        self.db.record_kill("a swamp eel", self.room_key, 2100, "Sunken Fen", xp_gained=1000)
        self.db.record_kill("a swamp eel", self.room_key, 2100, "Sunken Fen", xp_gained=1000)
        penalized, baseline = engine.detect_xp_penalty("a swamp eel", 300)
        self.assertTrue(penalized)
        self.assertEqual(baseline, 1000.0)

        # Same character, different remort class: no first-class penalty history.
        self.db.update_character_vitals(class_name="Warrior", level=30)
        penalized, baseline = engine.detect_xp_penalty("a swamp eel", 300)
        self.assertFalse(penalized)
        self.assertEqual(baseline, 300.0)

    def test_replay_20_kills_no_death_and_full_combat_logs(self) -> None:
        gate = CommandGate(self.db, lambda c: asyncio.sleep(0, result=[]), clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, bp_safety_buffer=15)
        engine = CombatEngine(self.db, gate, surv, clock=self.clock)

        for i in range(1, 21):
            mob = f"a swamp eel #{i}"
            lines = [
                "[1000/1000hp 100/100bp 500/500mv Room: <#2100> ] >",
                f"Your slash hits {mob}!",
                f"<960/1000hp 95/100bp 500mv 10000/50000 -800 >[dusk]",
                f"{mob} is slightly scratched.",
                f"{mob}'s shock brushes you.",
                f"<940/1000hp 90/100bp 498mv 10000/50000 -800 >[dusk]",
                f"{mob} has some cuts.",
                f"Your Apocalypse MUTILATES {mob}!",
                f"{mob} is DYING.",
                f"{mob} is DEAD!!",
                f"You receive {400 + i} experience points.",
                f"You get 15 gold pieces from the corpse of {mob}.",
                "[940/1000hp 90/100bp 498/500mv Room: <#2100> ] >",
            ]
            self.clock.advance(2.5)
            engine.replay_lines(lines)
            # Reset HP in state between pulls
            self.db.update_character_vitals(hp_cur=1000, resource_cur=100)

        logs = self.db.get_combat_logs()
        self.assertEqual(len(logs), 20)
        self.assertTrue(all(r["result"] == "victory" for r in logs))
        self.assertEqual(logs[0]["xp_gained"], 401)
        self.assertEqual(logs[-1]["xp_gained"], 420)
        recent = self.db.get_combat_logs(limit=5)
        self.assertEqual([row["xp_gained"] for row in recent], [416, 417, 418, 419, 420])
        self.assertTrue(all(r["rounds"] >= 2 for r in logs))
        self.assertTrue(all(r["damage_dealt_events"] >= 2 for r in logs))

    def test_flee_triggers_on_hp_threshold_and_outnumbered_after_reading_helps(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "help wimpy":
                return ["Syntax: wimpy <hitpoints>", "Sets automatic flee HP."]
            if cmd == "help flee":
                return ["Syntax: flee", "Attempts to escape from combat (loses XP)."]
            if cmd == "flee":
                return ["You flee from combat! You lose 50 experience points."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        engine = CombatEngine(
            self.db,
            gate,
            surv,
            config=CombatConfig(flee_hp_pct=0.35, outnumbered_threshold=2),
            clock=self.clock,
        )

        # Above 35% HP and 1 mob -> must NOT flee
        engine.replay_lines([
            "Your slash hits a big eel!",
            "<500/1000hp 90/100bp 500mv 1000/5000 -800 >[dusk]",
        ])
        should, _ = engine.should_flee()
        self.assertFalse(should)

        # Drop below 35% HP -> MUST read helps first and flee
        engine.replay_lines(["<320/1000hp 90/100bp 500mv 1000/5000 -800 >[dusk]"])
        res1 = asyncio.run(
            engine.run_combat_step("eel", [CombatActionSpec("kill {target}", "kill")])
        )
        self.assertEqual(res1["outcome"], "fled")
        self.assertIn("help wimpy", sent)
        self.assertIn("help flee", sent)
        self.assertLess(sent.index("help flee"), sent.index("flee"))
        logs = self.db.get_combat_logs()
        self.assertEqual(logs[-1]["result"], "fled")

        # Outnumbered: mid-fight arrival "X floats in from the north." pushes enemies -> 2 -> flee!
        self.db.update_character_vitals(hp_cur=950, hp_max=1000)
        engine.replay_lines([
            "Your slash hits a big eel!",
            "<950/1000hp 90/100bp 500mv 1000/5000 -800 >[dusk]",
            "a giant kraken floats in from the north.",
        ])
        self.assertEqual(engine.enemy_count(), 2)
        should2, reason2 = engine.should_flee()
        self.assertTrue(should2)
        self.assertIn("outnumbered", reason2 or "")

    def test_failed_combat_command_never_sent_more_than_3_times_and_replaced(self) -> None:
        sent: list[str] = []
        round_no = 0

        async def transport(cmd: str) -> list[str]:
            nonlocal round_no
            sent.append(cmd)
            if cmd == "cast 'apocalypse' eel":
                return ["You don't have enough mana."]
            if cmd == "kick eel":
                return ["You must be standing to do that!"]
            if cmd == "stand":
                return ["You stand up."]
            if cmd == "kill eel":
                round_no += 1
                return [
                    "Your slash hits a big eel!",
                    f"<{1000 - round_no * 5}/1000hp 100/100bp 500mv 1000/5000 -800 >[dusk]",
                ]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        engine = CombatEngine(self.db, gate, surv, clock=self.clock)

        actions = [
            CombatActionSpec("cast 'apocalypse' {target}", "apocalypse", resource_cost=40, requires_bp_safe=False),
            CombatActionSpec("kick {target}", "kick"),
            CombatActionSpec("kill {target}", "kill"),
        ]

        # Across 10 rounds: failed apocalypse & kick are put on cooldown and replaced by stand + kill eel!
        for _ in range(10):
            res = asyncio.run(engine.run_combat_step("eel", actions))
            self.assertEqual(res["action"], "kill eel")
            self.assertEqual(res["outcome"], "ok")

        self.assertEqual(sent.count("cast 'apocalypse' eel"), 1)
        self.assertEqual(sent.count("kick eel"), 1)
        self.assertIn("stand", sent)
        self.assertEqual(sent.count("kill eel"), 10)

        # On unchanged fingerprint even bypassing cooldowns, CommandGate sends at most 3 times across 10 tries
        sent2: list[str] = []

        async def transport2(cmd: str) -> list[str]:
            sent2.append(cmd)
            return ["You don't have enough mana."]

        gate2 = CommandGate(self.db, transport2, clock=self.clock)
        for _ in range(10):
            try:
                asyncio.run(gate2.send("cast 'apocalypse' eel", respect_cooldown=False))
            except Exception:
                pass
        self.assertLessEqual(sent2.count("cast 'apocalypse' eel"), 3)

    def test_forced_death_starts_15min_timer_and_takes_shortest_path_recovery(self) -> None:
        # Build rooms: recall (1716) -> 1717 -> 1718 (death room), plus longer 4-step detour
        r_recall = self.db.upsert_room(1716, "Temple Recall", "Midgaard")
        r_mid = self.db.upsert_room(1717, "Market Road", "Midgaard")
        r_death = self.db.upsert_room(1718, "Eel Cavern", "Sunken Fen")
        self.db.upsert_room_exit(r_recall, "north", to_room_key=r_mid, to_vnum=1717, verified=True)
        self.db.upsert_room_exit(r_mid, "east", to_room_key=r_death, to_vnum=1718, verified=True)

        self.db.update_character_vitals(
            hp_cur=20,
            hp_max=1000,
            room_vnum=1718,
            room_title="Eel Cavern",
            room_area="Sunken Fen",
            room_key=r_death,
        )

        sent: list[str] = []
        room_vnum_cur = 1716

        async def transport(cmd: str) -> list[str]:
            nonlocal room_vnum_cur
            sent.append(cmd)
            if cmd == "help recall":
                return ["Syntax: recall", "Returns you to your temple recall."]
            if cmd == "help supplicate":
                return ["Syntax: supplicate corpse", "Asks your deity to summon your corpse."]
            if cmd == "north":
                room_vnum_cur = 1717
                self.db.update_character_vitals(room_vnum=1717, room_key=r_mid)
                return ["Market Road", "A cobbled street.", "[Exits: east south]"]
            if cmd == "east":
                room_vnum_cur = 1718
                self.db.update_character_vitals(room_vnum=1718, room_key=r_death)
                return ["Eel Cavern", "Dark mossy rocks.", "[Exits: west]"]
            if cmd == "get all corpse":
                return ["You get a flaming sword from the corpse of Kael."]
            if cmd == "wear all":
                return ["You wield a flaming sword."]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        mapper = WorldMapper(self.db, gate, mirror_to_mudlet=False)
        engine = CombatEngine(self.db, gate, surv, clock=self.clock)

        # Replay forced death
        engine.replay_lines([
            "Your slash hits an elder dragon!",
            "an elder dragon's breath CHARS you.",
            "You have been KILLED!!",
        ])

        rem = surv.corpse_time_remaining()
        self.assertIsNotNone(rem)
        self.assertAlmostEqual(rem, 900.0, places=1)
        death_logs = self.db.get_combat_logs()
        self.assertEqual(death_logs[-1]["result"], "death")

        # Reincarnate at Temple Recall (1716) and recover corpse along shortest verified path
        self.db.update_character_vitals(room_vnum=1716, room_key=r_recall, hp_cur=100)
        mapper.current_room_key = r_recall
        # Unflag death room dangerous only if safe path was blocked — wait: if death room was flagged dangerous,
        # let's check both behaviors: with safe path blocked by dangerous room + supplicate available -> supplicates;
        # when death room is safe (or path is verified safe), walks shortest path!
        # Let's test shortest verified path first (clearing dangerous flag on cavern entrance) then supplicate on blocked path!
        self.db.conn.execute("UPDATE rooms SET dangerous = 0 WHERE room_key = ?", (r_death,))
        self.db.conn.commit()

        rec_res = asyncio.run(surv.recover_corpse(r_death, r_recall, mapper=mapper))
        self.assertEqual(rec_res["outcome"], "recovered")
        self.assertEqual(rec_res["method"], "path")
        self.assertEqual(rec_res["steps"], 2)
        self.assertIn("north", sent)
        self.assertIn("east", sent)
        self.assertIn("get all corpse", sent)
        self.assertIn("wear all", sent)
        self.assertIsNone(surv.corpse_time_remaining())

        # Now verify supplication triggers when path is dangerous/blocked
        surv.start_corpse_timer(room_vnum=1718, room_key=r_death)
        self.db.flag_room_dangerous(r_death, "lethal_trap")
        rec_sup = asyncio.run(surv.recover_corpse(r_death, r_recall, mapper=mapper))
        self.assertEqual(rec_sup["outcome"], "recovered")
        self.assertEqual(rec_sup["method"], "supplicate")
        self.assertIn("supplicate corpse", sent)

    def test_late_xp_after_out_of_combat_prompt_updates_pending_kill(self) -> None:
        gate = CommandGate(
            self.db,
            lambda cmd: asyncio.sleep(0, result=[]),
            clock=self.clock,
        )
        survival = SurvivalPlanner(self.db, gate, clock=self.clock)
        catalogue = CatalogueManager(self.db, gate, survival, clock=self.clock)
        engine = CombatEngine(
            self.db,
            gate,
            survival,
            catalogue=catalogue,
            clock=self.clock,
        )

        # The kill and out-of-combat prompt arrive before the XP line.
        engine.replay_lines([
            "Your slash MUTILATES a swamp eel!",
            "a swamp eel is DEAD!!",
            "[1000/1000hp 100/100bp 500/500mv Room: <#2100> ] >",
        ])
        self.assertIsNone(engine.active_fight)
        self.assertIsNotNone(catalogue._pending_kill)
        self.assertEqual(
            self.db.conn.execute("SELECT COUNT(*) FROM kill_history").fetchone()[0],
            0,
        )

        # The delayed XP event must complete the pending kill, not be discarded.
        engine.replay_lines(["You receive 45 experience points."])
        self.assertIsNone(catalogue._pending_kill)
        rows = self.db.conn.execute(
            "SELECT xp_gained FROM kill_history WHERE LOWER(mob_name) LIKE '%swamp eel%'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0]["xp_gained"]), 45)
        baseline = self.db.conn.execute(
            """
            SELECT avg_xp, samples FROM mob_xp_baselines_by_character_class
            WHERE LOWER(mob_name) LIKE '%swamp eel%' AND char_key = 'kael'
              AND class_key = 'demon' AND player_level = 30
            """
        ).fetchone()
        self.assertIsNotNone(baseline)
        self.assertEqual(int(baseline["samples"]), 1)
        self.assertEqual(float(baseline["avg_xp"]), 45.0)

        # If XP never arrives, the following out-of-combat prompt must still
        # flush the unresolved kill instead of retaining it indefinitely.
        engine.replay_lines([
            "Your slash MUTILATES a bog rat!",
            "a bog rat is DEAD!!",
            "[1000/1000hp 100/100bp 500/500mv Room: <#2100> ] >",
        ])
        self.assertIsNotNone(catalogue._pending_kill)
        engine.replay_lines(["[1000/1000hp 100/100bp 500/500mv Room: <#2100> ] >"])
        self.assertIsNone(catalogue._pending_kill)
        unresolved = self.db.conn.execute(
            "SELECT xp_gained FROM kill_history WHERE LOWER(mob_name) LIKE '%bog rat%'"
        ).fetchall()
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(int(unresolved[0]["xp_gained"]), 0)

    def test_variety_cycle_fails_closed_without_room_verified_target_pipeline(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            return [
                "target is DEAD!!",
                "You receive 150 experience points.",
                "[1000/1000hp 100/100bp 500mv Room: <#2100> ] >",
            ]

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        engine = CombatEngine(self.db, gate, surv, clock=self.clock)
        candidates = [
            {
                "name": "a sun bunny",
                "keyword": "bunny",
                "mob_alignment": "good",
                "room_key": "historical-room-2",
                "path": [("north", "historical-room-2")],
            }
        ]
        retest_called = False

        async def mock_retest() -> int:
            nonlocal retest_called
            retest_called = True
            return 980

        result = asyncio.run(
            engine.run_variety_cycle(
                target_mob="a big eel",
                baseline_xp=1000,
                trigger_xp=200,
                candidate_easy_mobs=candidates,
                retest_target_fn=mock_retest,
            )
        )

        self.assertFalse(result["ran"])
        self.assertEqual(result["killed"], 0)
        self.assertEqual(result["reason"], "requires_room_verified_combat_pipeline")
        self.assertEqual(sent, [])
        self.assertFalse(retest_called)
        rows = self.db.conn.execute("SELECT * FROM variety_cycles").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["mobs_killed_count"], 0)
        self.assertEqual(rows[0]["xp_recovered"], 0)
        self.assertIsNone(rows[0]["post_test_xp"])

    def test_demon_vampire_bp_never_reaches_zero_and_learns_absorb(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd.startswith("absorb"):
                # Demon absorb hits & restores bp (+18 bp)
                self.db.update_character_vitals(resource_cur=48, resource_max=100)
                return [
                    "Your absorb **** SMITES **** a big eel!",
                    "<800/1000hp 48/100bp 500mv 10000/50000 -800 >[dusk]",
                ]
            if cmd == "kill eel":
                return ["Your slash hits a big eel!"]
            return []

        gate = CommandGate(self.db, transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock, bp_safety_buffer=15)
        engine = CombatEngine(self.db, gate, surv, clock=self.clock)

        # Step 1: Learn `absorb` from observed combat log lines + bp gain!
        engine.replay_lines([
            "<900/1000hp 20/100bp 500mv 10000/50000 -800 >[dusk]",
            "Your absorb **** SMITES **** a big eel",
            "<900/1000hp 42/100bp 500mv 10000/50000 -800 >[dusk]",
        ])
        learned = surv.get_preferred_bp_refill_commands("Demon")
        self.assertIn("absorb", learned)

        # Step 2: bp drops to 30 (below 40% early threshold of 100bp, still well above buffer 15)
        # Engine MUST refill early via `absorb` and MUST NOT cast high-bp skill (cost 20 would drop <= 15!)
        self.db.update_character_vitals(hp_cur=800, hp_max=1000, resource_cur=30, resource_max=100)
        actions = [
            CombatActionSpec("bloodburn {target}", "bloodburn", resource_cost=20, requires_bp_safe=True),
            CombatActionSpec("kill {target}", "kill", resource_cost=0, requires_bp_safe=False),
        ]
        res = asyncio.run(engine.run_combat_step("eel", actions))
        self.assertEqual(res["outcome"], "refilled_bp")
        self.assertTrue(sent[-1].startswith("absorb"))
        self.assertGreater(self.db.get_character_state()["resource_cur"], 15)

        # Step 3: Even if bp is near safety buffer (18) and cost is 5 (remaining 13 <= 15), high-bp skill is blocked
        self.db.update_character_vitals(resource_cur=18, resource_max=100)
        gate.clear_cooldown("survival:bp_refill:absorb")
        res2 = asyncio.run(engine.run_combat_step("eel", actions))
        self.assertNotIn("bloodburn eel", sent)
        self.assertGreater(self.db.get_character_state()["resource_cur"], 0)

    def test_should_flee_does_not_treat_missing_or_zero_hp_max_as_100(self) -> None:
        async def noop_transport(cmd: str) -> list[str]:
            return []

        gate = CommandGate(self.db, noop_transport, clock=self.clock)
        surv = SurvivalPlanner(self.db, gate, clock=self.clock)
        engine = CombatEngine(self.db, gate, surv, clock=self.clock)
        engine._ensure_fight("a bog rat", "rat")

        # Explicitly set hp_max to None/0 while hp_cur=15 (would be <35% if 100 were assumed)
        self.db.conn.execute(
            "UPDATE character_state SET hp_cur = 15, hp_max = NULL WHERE id = 1"
        )
        self.db.conn.commit()
        flee_none, reason_none = engine.should_flee()
        self.assertFalse(flee_none)
        self.assertIsNone(reason_none)

        self.db.conn.execute(
            "UPDATE character_state SET hp_cur = 15, hp_max = 0 WHERE id = 1"
        )
        self.db.conn.commit()
        flee_zero, reason_zero = engine.should_flee()
        self.assertFalse(flee_zero)
        self.assertIsNone(reason_zero)

        # With verified hp_max=100, low HP (15/100 < 35%) MUST flee as before
        self.db.conn.execute(
            "UPDATE character_state SET hp_cur = 15, hp_max = 100 WHERE id = 1"
        )
        self.db.conn.commit()
        flee_ok, reason_ok = engine.should_flee()
        self.assertTrue(flee_ok)
        self.assertIn("low_hp:", str(reason_ok))


if __name__ == "__main__":
    unittest.main()
