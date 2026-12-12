"""Five-part simulated acceptance test suite for Dawn of Demise autonomous bot.

Covers all 5 acceptance scenarios through the Mudlet-architecture pipeline
(BotBrain -> BotOrchestrator -> CommandGate -> SQLite DB) using a deterministic
simulated Dawn of Demise world:
  1. Multi-room exploration and autonomous progression (10 kills).
  2. Target selection and rejection of dangerous/service mobs.
  3. Survival, fleeing (<40% HP and >40% single-round burst), and recovery.
  4. Command safety (CommandGate repeat guard, Zeus tell halt) & immediate #botstop.
  5. Three-minute idle / silent-game stability (180s simulated clock, bounded logs & commands).
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.combat import CombatActionSpec
from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.login import LoginState


class FakeClock:
    def __init__(self, start: float = 10_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class SimulatedDoDWorld:
    """Deterministic multi-room Dawn of Demise world simulator fed via Mudlet transport."""

    def __init__(self) -> None:
        self.room_vnum = 100
        self.hp_cur = 34
        self.hp_max = 34
        self.mana_cur = 112
        self.mana_max = 112
        self.mv_cur = 100
        self.mv_max = 100
        self.xp_total = 0
        self.kills = 0
        self.commands_sent: list[str] = []
        self.rooms: dict[int, dict[str, Any]] = {
            100: {
                "title": "Temple Courtyard",
                "area": "Temple of Knat",
                "desc": "A quiet flagstone courtyard.",
                "exits": {"north": 101, "east": 102},
                "mobs": [
                    {"name": "A small cellar rat", "kw": "rat", "hp": 10, "dmg": 2, "consider": "A small cellar rat is no match for you, and looks weak.", "xp": 35},
                ],
            },
            101: {
                "title": "Northern Cloister",
                "area": "Temple of Knat",
                "desc": "Mossy stone pillars line a narrow walkway.",
                "exits": {"south": 100, "east": 103},
                "mobs": [
                    {"name": "A cave bat", "kw": "bat", "hp": 10, "dmg": 2, "consider": "A cave bat is less experienced than you, and looks frail.", "xp": 40},
                    {"name": "A gray mouse", "kw": "mouse", "hp": 10, "dmg": 1, "consider": "A gray mouse is no match for you, and looks puny.", "xp": 30},
                ],
            },
            102: {
                "title": "Eastern Archway",
                "area": "Temple of Knat",
                "desc": "An arched passage with worn cobblestones.",
                "exits": {"west": 100, "north": 103},
                "mobs": [
                    {"name": "A sickly kobold", "kw": "kobold", "hp": 12, "dmg": 3, "consider": "A sickly kobold is slightly less experienced than you, and looks weak.", "xp": 45},
                ],
            },
            103: {
                "title": "Outer Training Yard",
                "area": "Temple of Knat",
                "desc": "Wooden dummies stand beside cracked flagstones.",
                "exits": {"west": 101, "south": 102},
                "mobs": [
                    {"name": "A young goblin", "kw": "goblin", "hp": 12, "dmg": 3, "consider": "A young goblin is less experienced than you, and looks weak.", "xp": 50},
                ],
            },
        }
        self._respawn_templates = {
            vnum: [dict(m) for m in r["mobs"]] for vnum, r in self.rooms.items()
        }
        self.fighting_mob: dict[str, Any] | None = None

    def prompt(self) -> str:
        if self.fighting_mob is not None:
            return f"<{self.hp_cur}/{self.hp_max}hp {self.mana_cur}/{self.mana_max}m {self.mv_cur}mv 100/1000 0 >[wounded]"
        return f"[{self.hp_cur}/{self.hp_max}hp {self.mana_cur}/{self.mana_max}m {self.mv_cur}/{self.mv_max}mv Room: <#{self.room_vnum}> ] >"

    def _look_lines(self) -> list[str]:
        rm = self.rooms[self.room_vnum]
        if not rm["mobs"] and self._respawn_templates.get(self.room_vnum):
            # Respawn room mobs when room is empty on re-entry
            rm["mobs"] = [dict(m) for m in self._respawn_templates[self.room_vnum]]
        exits_str = ", ".join(rm["exits"].keys())
        lines = [
            rm["title"],
            rm["desc"],
            f"Exits: {exits_str}.",
        ]
        for m in rm["mobs"]:
            lines.append(f"{m['name']} is standing here.")
        lines.append(self.prompt())
        return lines

    def handle(self, cmd: str) -> list[str]:
        self.commands_sent.append(cmd)
        low = cmd.strip().lower()
        rm = self.rooms[self.room_vnum]

        if low == "score":
            return [
                "Name : Loriska   Class : Cleric   Race : Human",
                "Level : 3       Alignment : Good (350)",
                f"Hitpoints : {self.hp_cur} of {self.hp_max}   Mana : {self.mana_cur} of {self.mana_max}   Move : {self.mv_cur} of {self.mv_max}",
                f"Experience : {self.xp_total}   Total Copper : 250",
                self.prompt(),
            ]
        if low in ("eq", "equipment"):
            return ["You are using:", "<wielded> a wooden mace", self.prompt()]
        if low in ("inv", "inventory"):
            return ["You are carrying:", "  Nothing.", self.prompt()]
        if low in ("aff", "affects", "affected"):
            return ["You are not affected by anything.", self.prompt()]
        if low == "areas":
            return ["Author | Area | Avg | Recommended |", "Minex | Temple of Knat | 3 | 1 - 5 |", self.prompt()]
        if low.startswith("help "):
            topic = low.split(" ", 1)[1]
            return [f"Help for {topic}: basic command or skill.", self.prompt()]
        if low in ("look", "l"):
            return self._look_lines()
        if low == "where":
            return [
                f"Players near you in {rm['area']}:",
                f"Loriska          {rm['title']}",
                self.prompt(),
            ]
        if low in ("rest", "sleep"):
            self.hp_cur = self.hp_max
            self.mana_cur = self.mana_max
            self.mv_cur = self.mv_max
            return ["You sit down and rest, recovering your strength.", self.prompt()]
        if low == "stand":
            return ["You stand up.", self.prompt()]
        if low in ("n", "north", "s", "south", "e", "east", "w", "west"):
            dmap = {"n": "north", "s": "south", "e": "east", "w": "west"}
            d = dmap.get(low, low)
            nxt = rm["exits"].get(d)
            if nxt is None:
                return ["Alas, you cannot go that way.", self.prompt()]
            self.room_vnum = nxt
            return self._look_lines()
        if low.startswith("consider "):
            kw = low.split(" ", 1)[1].strip()
            for m in rm["mobs"]:
                if kw == m["kw"] or kw in m["name"].lower():
                    return [m["consider"], self.prompt()]
            return ["Consider whom?", self.prompt()]
        if low.startswith("kill ") or low.startswith("cast "):
            kw = low.split()[-1].strip("'\"")
            target = self.fighting_mob
            if target is None:
                for m in rm["mobs"]:
                    if kw == m["kw"] or kw in m["name"].lower():
                        target = m
                        self.fighting_mob = m
                        break
            if target is None:
                return ["They aren't here.", self.prompt()]
            # One decisive round kills safe test mobs
            rm["mobs"] = [m for m in rm["mobs"] if m is not target]
            self.fighting_mob = None
            self.kills += 1
            self.xp_total += int(target["xp"])
            self.hp_cur = max(1, self.hp_cur - int(target["dmg"]))
            return [
                f"Your pound devastates {target['name']}!",
                f"{target['name']} is DEAD!!",
                f"You receive {target['xp']} experience points.",
                self.prompt(),
            ]
        return ["Ok.", self.prompt()]


class TestPhaseAcceptanceGameplay(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_brain(self, name: str, transport_fn: Any) -> BotBrain:
        db_path = Path(self.tmp.name) / f"{name}.db"
        prof_path = Path(self.tmp.name) / f"{name}_profiles.json"
        cfg = BotConfig(
            db_path=str(db_path),
            profiles_path=str(prof_path),
            non_combat_min_delay=0.0,
            non_combat_max_delay=0.0,
        )
        brain = BotBrain(cfg, clock=self.clock)
        brain.gate = CommandGate(
            brain.db,
            transport_fn,
            clock=self.clock,
            is_stopped=lambda: brain.kill_switch_active,
        )
        for mod in (
            brain.mapper,
            brain.combat,
            brain.survival,
            brain.equipment,
            brain.skills,
            brain.quests,
            brain.supplies,
            brain.bosses,
            brain.hunting,
            brain.prompt_manager,
            brain.crawler,
            brain.orchestrator,
        ):
            if hasattr(mod, "gate"):
                mod.gate = brain.gate
        brain.login.state = LoginState.LOGGED_IN
        brain.kill_switch_active = False
        return brain

    def test_1_multi_room_exploration_and_autonomous_progression(self) -> None:
        world = SimulatedDoDWorld()

        async def mudlet_transport(cmd: str) -> list[str]:
            lines = world.handle(cmd)
            for ln in lines:
                brain.combat.feed_line(ln)
            return lines

        brain = self._make_brain("accept1", mudlet_transport)
        try:
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=3,
                hp_cur=34,
                hp_max=34,
                resource_type="m",
                resource_cur=112,
                resource_max=112,
                prompt_verified=1,
            )
            # Mark startup help/areas/where verified & sync initial equipment + room
            brain.db.set_kv("starter_bootstrap_done", True)
            brain.db.set_kv("kill_switch_active", False)
            brain.db.save_command_capture("help Cleric", "Cleric spells", "Cleric spells")
            brain.db.save_command_capture("areas", "Temple of Knat", "Temple of Knat")
            brain.db.upsert_command_registry(
                command_name="where", category="info", help_verified=True
            )
            brain.db.upsert_equipped_gear(
                slot="wield",
                item_key="wooden_mace",
                item_name="a wooden mace",
                keyword="mace",
                score=10.0,
            )
            asyncio.run(brain.mapper.sync_current_room())

            # Seed known safe heal spell so BossEngine never blocks safe starter fights
            brain.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
            brain.db.upsert_character_skill(
                char_name="Loriska", class_name="Cleric", skill_type="Spell",
                skill_name="cure light", unlocked_level=1, current_pct=95, adept_pct=95, category="survival",
            )

            brain.orchestrator.start("#botstart")
            for _ in range(90):
                if world.kills >= 10:
                    break
                st = brain.db.get_character_state()
                if (st.get("hp_cur") or 0) < int((st.get("hp_max") or 34) * 0.7):
                    brain.db.update_character_vitals(hp_cur=world.hp_max)
                    world.hp_cur = world.hp_max
                asyncio.run(brain.orchestrator.step_once())
                self.clock.advance(1.5)

            self.assertGreaterEqual(world.kills, 10)
            rooms = brain.db.conn.execute("SELECT DISTINCT vnum FROM rooms WHERE visited = 1").fetchall()
            self.assertGreaterEqual(len(rooms), 3, f"Expected multi-room exploration, saw {[r['vnum'] for r in rooms]}")
            k_cnt = brain.db.conn.execute("SELECT COUNT(*) AS c FROM kill_history").fetchone()["c"]
            self.assertGreaterEqual(k_cnt, 10)
        finally:
            brain.db.close()

    def test_2_target_selection_and_rejection_of_dangerous_and_service_mobs(self) -> None:
        sent: list[str] = []

        async def mudlet_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            low = cmd.strip().lower()
            if low == "consider gorak":
                return ["Gorak the Destroyer looks about as experienced as you, and is built like a fortress."]
            if low == "consider rat":
                return ["A small cellar rat is no match for you, and looks weak."]
            if low == "kill rat":
                return [
                    "Your pound destroys A small cellar rat!",
                    "A small cellar rat is DEAD!!",
                    "You receive 40 experience points.",
                    "[34/34hp 112/112m 100/100mv Room: <#200> ] >",
                ]
            return ["Ok."]

        brain = self._make_brain("accept2", mudlet_transport)
        try:
            rk = brain.db.upsert_room(200, "Busy Plaza", "Midgaard", visited=True)
            brain.db.conn.execute(
                "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
                (
                    '["The postmaster is here.", "The Midgaard banker stands here.", '
                    '"A city guard stands here.", "Gorak the Destroyer is here.", "A small cellar rat is here."]',
                    rk,
                ),
            )
            brain.db.conn.commit()
            brain.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=3,
                hp_cur=34,
                hp_max=34,
                resource_type="m",
                resource_cur=112,
                resource_max=112,
                room_vnum=200,
                room_title="Busy Plaza",
                room_area="Midgaard",
                room_key=rk,
                prompt_verified=1,
            )

            pick = asyncio.run(brain.hunting.pick_target(brain.db.get_character_state()))
            self.assertTrue(pick["found"])
            self.assertEqual(pick["keyword"], "rat")
            excl_map = {e["mob_name"]: e["reason"] for e in pick["excluded"]}
            self.assertIn("postmaster", " ".join(excl_map.keys()).lower())
            self.assertIn("banker", " ".join(excl_map.keys()).lower())
            self.assertIn("guard", " ".join(excl_map.keys()).lower())

            # Now remove the safe rat so only Gorak + service NPCs remain -> Gorak must be rejected via consider
            brain.db.conn.execute(
                "UPDATE rooms SET mobs_seen_json = ? WHERE room_key = ?",
                (
                    '["The postmaster is here.", "The Midgaard banker stands here.", '
                    '"A city guard stands here.", "Gorak the Destroyer is here."]',
                    rk,
                ),
            )
            brain.db.conn.commit()
            pick2 = asyncio.run(brain.hunting.pick_target(brain.db.get_character_state()))
            self.assertFalse(pick2["found"])
            excl_map2 = {e["mob_name"]: e["reason"] for e in pick2["excluded"]}
            self.assertEqual(excl_map2.get("Gorak the Destroyer"), "consider_far_stronger")

            # Must never have tried to kill or consider service NPCs, and never kill Gorak
            self.assertFalse(any("postmaster" in c or "banker" in c or "guard" in c or "kill gorak" in c for c in sent), sent)
        finally:
            brain.db.close()

    def test_3_survival_fleeing_and_recovery(self) -> None:
        sent: list[str] = []

        async def mudlet_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            low = cmd.strip().lower()
            if low == "flee":
                return ["You flee from combat! You lose 15 experience points.", "[12/34hp 112/112m 95/100mv Room: <#300> ] >"]
            if low in ("help wimpy", "help flee"):
                return ["Syntax: flee / wimpy"]
            if low in ("rest", "sleep"):
                brain.db.update_character_vitals(hp_cur=34, hp_max=34, mv_cur=100, in_combat=0)
                return ["You rest and recover.", "[34/34hp 112/112m 100/100mv Room: <#300> ] >"]
            return ["Ok."]

        brain = self._make_brain("accept3", mudlet_transport)
        try:
            r1 = brain.db.upsert_room(300, "Safe Clearing", "Forest", visited=True)
            r2 = brain.db.upsert_room(301, "Orc Den", "Forest", visited=True)
            brain.db.upsert_room_exit(r1, "north", to_room_key=r2, to_vnum=301, verified=True)
            brain.db.upsert_room_exit(r2, "south", to_room_key=r1, to_vnum=300, verified=True)
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=3,
                hp_cur=34,
                hp_max=34,
                resource_type="m",
                resource_cur=112,
                resource_max=112,
                room_vnum=301,
                room_title="Orc Den",
                room_area="Forest",
                room_key=r2,
                prompt_verified=1,
            )

            # Part A: Single-round burst > 40% max HP triggers immediate flee even with >40% HP left (20/34 = 58.8%)
            brain.combat._ensure_fight("An angry orc", "orc")
            brain.combat.active_fight.rounds = 3
            brain.combat.active_fight.round_damages = [16]  # 16 > 0.40 * 34 (13.6)
            brain.db.update_character_vitals(hp_cur=20, hp_max=34, in_combat=1)
            should_burst, why_burst = brain.combat.should_flee()
            self.assertTrue(should_burst)
            self.assertIn("single_round_burst_over_40pct", str(why_burst))

            # Part B: Low HP < 40% also triggers flee & records flee avoidance until level-up
            brain.combat.active_fight.round_damages = [5]
            brain.db.update_character_vitals(hp_cur=12, hp_max=34, in_combat=1)
            res = asyncio.run(
                brain.combat.run_combat_step("orc", [CombatActionSpec("kill {target}", "kill")], mob_name="An angry orc")
            )
            self.assertEqual(res["outcome"], "fled")
            self.assertIn("flee", sent)

            excl_same_lvl, why_same = brain.hunting.is_excluded_mob("An angry orc", brain.db.get_character_state(), room_key=r2)
            self.assertTrue(excl_same_lvl)
            self.assertEqual(why_same, "fled_previously_wait_level_up")

            self.assertTrue(brain.db.is_mob_flee_avoided("An angry orc", 3))
            self.assertFalse(brain.db.is_mob_flee_avoided("An angry orc", 4))

            # Recovery rests back to full HP
            asyncio.run(brain.survival.rest_for_next_fight())
            self.assertEqual(brain.db.get_character_state()["hp_cur"], 34)

            # Still avoided at level 3; cleared upon leveling to level 4 (once 15m lockout/readiness also clears)
            self.clock.advance(905.0)
            brain.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
            brain.db.upsert_character_skill(
                char_name="Loriska", class_name="Cleric", skill_type="Spell",
                skill_name="cure light", unlocked_level=1, current_pct=95, adept_pct=95, category="survival",
            )
            brain.db.update_character_vitals(level=4, hp_cur=70, hp_max=70)
            excl_next_lvl, why_next_lvl = brain.hunting.is_excluded_mob("An angry orc", brain.db.get_character_state(), room_key=r2)
            self.assertFalse(excl_next_lvl, f"Expected safe at level 4 after recovery, got {why_next_lvl}")
        finally:
            brain.db.close()

    def test_4_command_safety_commandgate_tell_halt_and_immediate_botstop(self) -> None:
        sent: list[str] = []

        async def mudlet_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "eat bread":
                return ["You do not have that item."]
            return ["Ok."]

        brain = self._make_brain("accept4", mudlet_transport)
        try:
            brain.db.update_character_vitals(char_name="Loriska", class_name="Cleric", level=3, hp_cur=34, hp_max=34)

            # 1) CommandGate <= 3 identical failing sends in 30s without state change
            for _ in range(6):
                try:
                    asyncio.run(brain.gate.send("eat bread", respect_cooldown=False))
                except FailedActionError:
                    pass
            self.assertEqual(sent.count("eat bread"), 3)

            # 2) Immediate #botstop via Mudlet bridge control event -> zero subsequent sends
            sent.clear()
            brain.orchestrator.start("#botstart")
            asyncio.run(brain._handle_bridge_message({"type": "control", "action": "botstop", "reason": "#botstop"}))
            self.assertTrue(brain.kill_switch_active)
            self.assertFalse(brain.orchestrator.running)
            with self.assertRaises(FailedActionError):
                asyncio.run(brain.gate.send("look"))
            self.assertEqual(sent, [])

            # 3) Private tell from "Zeus" halts bot immediately & logs alert
            brain.kill_switch_active = False
            brain.orchestrator.kill_switch_active = False
            brain.orchestrator.start("#botstart")
            brain.on_incoming_line("Zeus tells you, 'Status check'", "Zeus tells you, 'Status check'")
            self.assertTrue(brain.kill_switch_active)
            self.assertFalse(brain.orchestrator.running)
            self.assertIn("MESSAGE from Zeus: bot stopped", brain.panel_alert)
            with self.assertRaises(FailedActionError):
                asyncio.run(brain.gate.send("look"))
            self.assertEqual(sent, [])
        finally:
            brain.db.close()

    def test_5_three_minute_idle_and_silent_game_stability(self) -> None:
        sent: list[str] = []

        async def silent_or_empty_transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "look":
                return ["Quiet Sanctuary", "A silent room with no exits or mobs.", "Exits: none.", "[34/34hp 112/112m 100/100mv Room: <#400> ] >"]
            if cmd == "recall":
                return ["[34/34hp 112/112m 100/100mv Room: <#400> ] >"]
            return ["Ok."]

        brain = self._make_brain("accept5", silent_or_empty_transport)
        try:
            rk = brain.db.upsert_room(400, "Quiet Sanctuary", "Sanctum", visited=True)
            brain.db.update_character_vitals(
                char_name="Loriska",
                class_name="Cleric",
                level=3,
                hp_cur=34,
                hp_max=34,
                resource_type="m",
                resource_cur=112,
                resource_max=112,
                room_vnum=400,
                room_title="Quiet Sanctuary",
                room_area="Sanctum",
                room_key=rk,
                prompt_verified=1,
            )
            brain.orchestrator.start("#botstart")

            captured_logs: list[logging.LogRecord] = []

            class MemHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    captured_logs.append(record)

            mem_h = MemHandler()
            root_logger = logging.getLogger()
            root_logger.addHandler(mem_h)
            try:
                end_t = self.clock() + 180.0
                while self.clock() < end_t and not brain.orchestrator.is_stopped():
                    tx_before = int(getattr(brain.gate, "transmit_count", 0))
                    asyncio.run(brain.orchestrator.step_once())
                    tx_after = int(getattr(brain.gate, "transmit_count", 0))
                    # Simulate run_loop adaptive backoff: 0.05 -> 1 -> 2 -> 4 -> 5s when idle
                    if tx_after > tx_before:
                        step_dt = 1.0
                    else:
                        prev_sl = float(brain.orchestrator._run_loop_sleep_sec or 0.05)
                        step_dt = min(5.0, max(1.0, prev_sl * 2.0))
                        brain.orchestrator._run_loop_sleep_sec = step_dt
                    self.clock.advance(step_dt)
            finally:
                root_logger.removeHandler(mem_h)

            self.assertLess(len(captured_logs), 200, f"Too many log lines during 180s idle: {len(captured_logs)}")
            self.assertLess(len(sent), 40, f"Too many commands during 180s idle: {len(sent)} ({sent})")
        finally:
            brain.db.close()


if __name__ == "__main__":
    unittest.main()
