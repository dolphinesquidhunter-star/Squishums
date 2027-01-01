"""Comprehensive regression tests for the autonomous hunting, discovery, respawn,
circuit progression, and %R prompt pipeline in Dawn of Demise.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dod_bot_pkg.bosses import BossEngine
from dod_bot_pkg.catalogue import CatalogueManager
from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.command_gate import CommandGate
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.hunting import HuntingManager
from dod_bot_pkg.learning import LearningEngine
from dod_bot_pkg.mapper import WorldMapper
from dod_bot_pkg.orchestrator import BotOrchestrator
from dod_bot_pkg.parser import StreamParser
from dod_bot_pkg.planner import TaskPlanner
from dod_bot_pkg.prompt_manager import BOT_COMBAT_FPROMPT, BOT_STANDARD_PROMPT, PromptManager
from dod_bot_pkg.quests import QuestManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> float:
        self.now += float(sec)
        return self.now


def _build_stack(
    db: BotDatabase,
    transport: Any,
    clock: FakeClock,
    *,
    with_learning: bool = False,
) -> dict[str, Any]:
    stopped = {"v": False}
    gate = CommandGate(
        db,
        transport,
        clock=clock,
        is_stopped=lambda: stopped["v"],
    )
    surv = SurvivalPlanner(db, gate, clock=clock)
    cat = CatalogueManager(db, gate, surv, clock=clock)
    combat = CombatEngine(db, gate, surv, catalogue=cat, clock=clock)
    skills = SkillsManager(db, gate, surv)
    eq = EquipmentManager(db, gate, surv, catalogue=cat, clock=clock)
    mapper = WorldMapper(db, gate, mirror_to_mudlet=False, clock=clock, catalogue=cat)
    bosses = BossEngine(db, gate, surv, skills=skills, clock=clock)
    quests = QuestManager(db, gate, surv, catalogue=cat)
    learning = LearningEngine(db, clock=clock) if with_learning else None
    hunting = HuntingManager(
        db,
        gate,
        bosses=bosses,
        combat=combat,
        skills=skills,
        learning=learning,
        wall_clock=clock,
    )
    planner = TaskPlanner(
        db,
        surv,
        combat,
        skills,
        eq,
        mapper=mapper,
        quests=quests,
        bosses=bosses,
        catalogue=cat,
        hunting=hunting,
        learning=learning,
    )
    orch = BotOrchestrator(
        db=db,
        gate=gate,
        survival=surv,
        combat=combat,
        skills=skills,
        equipment=eq,
        mapper=mapper,
        catalogue=cat,
        planner=planner,
        quests=quests,
        bosses=bosses,
        hunting=hunting,
        learning=learning,
        wall_clock=clock,
        is_stopped=lambda: stopped["v"],
    )
    return {
        "stopped": stopped,
        "gate": gate,
        "surv": surv,
        "cat": cat,
        "combat": combat,
        "skills": skills,
        "eq": eq,
        "mapper": mapper,
        "bosses": bosses,
        "quests": quests,
        "learning": learning,
        "hunting": hunting,
        "planner": planner,
        "orch": orch,
    }


class TestPromptUpperRAndOriginalCapture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "prompt_r.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_prefers_upper_r_captures_default_prompts_and_parses_negative_vnum(self) -> None:
        sent: list[str] = []
        parser = StreamParser()

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            low = cmd.strip().lower()
            if low == "help prompt":
                return [
                    "%h - hitpoints, %H - max hitpoints",
                    "%r - carriage return / newline",
                    "%R - current room vnum (<#vnum>)",
                    "%c - opponent condition",
                ]
            if low == "prompt":
                return ["Your current prompt string is:", ""]
            if low == "fprompt":
                return ["You have no fighting prompt set."]
            if low.startswith("prompt [bot|") and "%r" in cmd:
                # Simulate literal %r split if ever tried
                return ["[BOT|41/41hp 129/129m 0/0bp 220/220mv 350 10/500 day Room:<#", "] >"]
            if low.startswith("prompt [bot|") and "%R" in cmd:
                line = "[BOT|41/41hp 129/129m 0/0bp 220/220mv 350 10/500 day Room:<#-12>] >"
                evts = parser.feed_line(line, is_prompt_hint=True)
                self.assertEqual(evts[0].data["room_vnum"], -12)
                self.db.update_character_vitals(last_prompt=line, room_vnum=-12, prompt_has_vnum=1)
                return [line]
            if low.startswith("fprompt "):
                return ["<BOTF|41/41hp 129/129m 0/0bp 220/220mv 350 10/500 day Room:<#-12> Opp:none>"]
            if low in ("prompt default", "fprompt default"):
                return ["Ok."]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        pm = PromptManager(self.db, gate)
        self.db.update_character_vitals(char_name="Loriska", class_name="Cleric", level=3)

        self.assertIn("%R", BOT_STANDARD_PROMPT)
        self.assertIn("%R", BOT_COMBAT_FPROMPT)

        ok = asyncio.run(pm.verify_and_enable_bot_prompts(char_level=3))
        self.assertTrue(ok)
        st = self.db.get_character_state()
        self.assertEqual(st["prompt_original"], "(default prompt)")
        self.assertEqual(st["fprompt_original"], "(default prompt)")
        self.assertEqual(int(st["prompt_has_vnum"]), 1)
        self.assertEqual(int(st["room_vnum"]), -12)
        self.assertTrue(bool(self.db.get_kv("bot_prompt_r_verified")))
        self.assertIn("Room:%R", self.db.get_kv("active_bot_prompt_format"))

        restored = asyncio.run(pm.restore_prompts())
        self.assertTrue(restored.restored)
        self.assertIn("prompt default", sent)
        self.assertIn("fprompt default", sent)

    def test_set_bot_prompts_falls_back_from_broken_r_to_upper_r(self) -> None:
        sent: list[str] = []

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            if cmd == "prompt":
                return ["Prompt: <%h/%Hhp>"]
            if cmd == "fprompt":
                return ["Fprompt: <%h/%Hhp %c>"]
            if cmd.startswith("prompt ") and "%r" in cmd:
                return ["[BOT|40/40hp Room:<#"]
            if cmd.startswith("prompt ") and "%R" in cmd:
                return ["[BOT|40/40hp Room:<#1730>] >"]
            if cmd.startswith("fprompt "):
                return ["<BOTF|40/40hp Room:<#1730> Opp:none>"]
            return ["Ok."]

        gate = CommandGate(self.db, transport, clock=self.clock)
        pm = PromptManager(self.db, gate)
        self.db.set_kv("verified_prompt_tokens", ["%h", "%H", "%r", "%R"])

        ok = asyncio.run(pm.set_bot_prompts("[BOT|%h/%Hhp Room:<#%r>] >", "<BOTF|%h/%Hhp Room:<#%r> Opp:%c>"))
        self.assertTrue(ok)
        self.assertTrue(any("%R" in c for c in sent))
        self.assertEqual(int(self.db.get_character_state()["room_vnum"]), 1730)
        self.assertTrue(bool(self.db.get_kv("bot_prompt_r_verified")))


class TestAutonomousHuntingPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "hunt_pipeline.db"
        self.db = BotDatabase(self.db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_01_live_repro_safe_room_keep_ladder_discovers_and_hunts_never_attacks_in_magical_room(self) -> None:
        """Lv3 Cleric in #1730 Magical Room with orc thief target must navigate out before combat."""
        world = {
            "vnum": 1730,
            "rooms": {
                1730: {
                    "title": "Magical Room",
                    "area": "Hobgoblin Keep",
                    "desc": "A peaceful glowing sanctuary where combat is forbidden.",
                    "exits": {"north": 1607},
                    "mobs": [],
                },
                1607: {
                    "title": "Outer Courtyard",
                    "area": "Hobgoblin Keep",
                    "desc": "Cracked flagstones surround the keep courtyard.",
                    "exits": {"south": 1730, "west": 1608},
                    "mobs": [],
                },
                1608: {
                    "title": "Outer Courtyard - West Wing",
                    "area": "Hobgoblin Keep",
                    "desc": "Shadowed ramparts hide lurking scouts.",
                    "exits": {"east": 1607},
                    "mobs": ["An orc thief"],
                },
            },
            "commands": [],
        }
        combat_cmds_in_1730: list[str] = []

        def look_for(vnum: int) -> list[str]:
            r = world["rooms"][vnum]
            lines = [
                r["title"],
                r["desc"],
                f"[Exits: {' '.join(r['exits'].keys())}]",
            ]
            for m in r["mobs"]:
                lines.append(f"{m} is sneaking around here.")
            lines.append(f"[BOT|41/41hp 129/129m 0/0bp 220/220mv 350 100/500 day Room:<#{vnum}>] >")
            return lines

        stack: dict[str, Any] = {}

        async def transport(cmd: str) -> list[str]:
            world["commands"].append(cmd)
            low = cmd.strip().lower()
            v = world["vnum"]
            if (low.startswith("kill ") or low.startswith("consider ") or low.startswith("cast ")) and v == 1730:
                combat_cmds_in_1730.append(cmd)
            if low == "look":
                lines = look_for(v)
            elif low in ("north", "south", "east", "west"):
                nxt = world["rooms"][v]["exits"].get(low)
                if nxt is None:
                    lines = ["Alas, you cannot go that way.", look_for(v)[-1]]
                else:
                    world["vnum"] = nxt
                    lines = look_for(nxt)
            elif low.startswith("consider "):
                kw = low.split()[-1]
                if any(kw in m.lower() for m in world["rooms"][v]["mobs"]):
                    lines = ["An orc thief is an easy match for you.", look_for(v)[-1]]
                else:
                    lines = ["You don't see them here.", look_for(v)[-1]]
            elif low.startswith("kill "):
                kw = low.split()[-1]
                matched = [m for m in world["rooms"][v]["mobs"] if kw in m.lower()]
                if matched:
                    mname = matched[0]
                    world["rooms"][v]["mobs"].remove(mname)
                    lines = [
                        f"Your pound hits {mname}.",
                        f"{mname} is DEAD!!",
                        "You receive 120 experience points.",
                        look_for(v)[-1],
                    ]
                else:
                    lines = ["They aren't here.", look_for(v)[-1]]
            else:
                lines = ["Ok.", look_for(v)[-1]]

            if not low.startswith("kill "):
                for ln in lines:
                    stack["combat"].feed_line(ln)
            return lines

        stack.update(_build_stack(self.db, transport, self.clock))
        r_magic = self.db.upsert_room(1730, "Magical Room", "Hobgoblin Keep", visited=True)
        self.db.upsert_room_exit(from_room_key=r_magic, direction="north")
        self.db.flag_room_no_combat(r_magic, reason="safe_room")
        self.db.upsert_quest_record(
            "Slay Yigos",
            "Defeat Yigos inside Hobgoblin Keep",
            status="pending",
            objective_type="slay",
            target_mob="Yigos",
            target_area="Hobgoblin Keep",
            source_type="starter",
        )
        self.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
        self.db.upsert_character_skill(char_name="Seraphina", class_name="Cleric", skill_type="Spell", skill_name="cure light", unlocked_level=1, current_pct=95, adept_pct=95, category="heal", practice_verified=True)
        self.db.upsert_character_skill(char_name="Loriska", class_name="Cleric", skill_type="Spell", skill_name="cure light", unlocked_level=1, current_pct=95, adept_pct=95, category="heal", practice_verified=True)
        self.db.upsert_equipped_gear(slot="wield", item_key="mace", item_name="a wooden mace", keyword="mace", score=5.0)
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("starter_bootstrap_done", True)
        self.db.update_character_vitals(
            char_name="Loriska",
            class_name="Cleric",
            level=3,
            hp_cur=41,
            hp_max=41,
            resource_type="mana",
            resource_cur=129,
            resource_max=129,
            mv_cur=220,
            mv_max=220,
            room_vnum=1730,
            room_title="Magical Room",
            room_area="Hobgoblin Keep",
            room_key=r_magic,
            prompt_verified=1,
            prompt_has_vnum=1,
            practice_points=0,
        )
        stack["orch"].start("#botstart")

        killed = False
        for _ in range(12):
            asyncio.run(stack["orch"].step_once())
            self.clock.advance(2.0)
            if self.db.conn.execute("SELECT COUNT(*) AS c FROM kill_history").fetchone()["c"] >= 1:
                killed = True
                break

        self.assertEqual(combat_cmds_in_1730, [], f"Never attack inside safe Magical Room: {combat_cmds_in_1730}")
        self.assertTrue(killed, f"Expected orc thief kill after discovery, cmds={world['commands']}")
        self.assertIn("north", world["commands"])
        self.assertIn("west", world["commands"])
        self.assertIn("kill thief", world["commands"])
        spawns = self.db.get_mob_spawns(mob_name="orc thief")
        self.assertTrue(any(s["room_vnum"] == 1608 for s in spawns))

    def test_02_known_spawn_navigation_arrival_verification_and_clean_keyword(self) -> None:
        """Known spawn routes across rooms, verifies arrival vnum, checks target, uses single keyword."""
        world_vnum = {"v": 200}
        rooms = {
            200: ("Town Square", "Crossroads", {"east": 201}, []),
            201: ("East Road", "Crossroads", {"west": 200, "north": 202}, []),
            202: ("Thief Alley", "Crossroads", {"south": 201}, ["An orc thief"]),
        }
        sent: list[str] = []
        stack: dict[str, Any] = {}

        def render(v: int) -> list[str]:
            t, a, ex, mobs = rooms[v]
            out = [t, "Dusty stones.", f"[Exits: {' '.join(ex.keys())}]"]
            for m in mobs:
                out.append(f"{m} is standing here.")
            out.append(f"[BOT|80/80hp 60/60m 0/0bp 100/100mv 0 0/1000 day Room:<#{v}>] >")
            return out

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            low = cmd.strip().lower()
            v = world_vnum["v"]
            if low in ("north", "east", "south", "west"):
                nxt = rooms[v][2].get(low)
                if nxt is None:
                    lines = ["Alas, you cannot go that way.", render(v)[-1]]
                else:
                    world_vnum["v"] = nxt
                    lines = render(nxt)
            elif low == "look":
                lines = render(v)
            elif low == "consider thief":
                lines = ["An orc thief looks weak.", render(v)[-1]]
            elif low == "kill thief":
                rooms[202][3].clear()
                lines = ["An orc thief is DEAD!!", "You receive 100 experience points.", render(v)[-1]]
            else:
                lines = ["Ok.", render(v)[-1]]
            if not low.startswith("kill "):
                for ln in lines:
                    stack["combat"].feed_line(ln)
            return lines

        stack.update(_build_stack(self.db, transport, self.clock))
        r200 = self.db.upsert_room(200, "Town Square", "Crossroads", visited=True)
        r201 = self.db.upsert_room(201, "East Road", "Crossroads", visited=True)
        r202 = self.db.upsert_room(202, "Thief Alley", "Crossroads", visited=True)
        self.db.upsert_room_exit(from_room_key=r200, direction="east", to_room_key=r201, to_vnum=201, verified=True)
        self.db.upsert_room_exit(from_room_key=r201, direction="west", to_room_key=r200, to_vnum=200, verified=True)
        self.db.upsert_room_exit(from_room_key=r201, direction="north", to_room_key=r202, to_vnum=202, verified=True)
        self.db.upsert_room_exit(from_room_key=r202, direction="south", to_room_key=r201, to_vnum=201, verified=True)
        self.db.record_mob_spawn("An orc thief", r202, 202, "Crossroads", state="confirmed_present")
        self.db.upsert_skill("Warrior", "Skill", 1, "rescue", 80)
        self.db.upsert_skill("Warrior", "Spell", 1, "cure light", 80)
        self.db.upsert_character_skill(char_name="Kael", class_name="Warrior", skill_type="Spell", skill_name="cure light", unlocked_level=1, current_pct=80, adept_pct=80, category="heal", practice_verified=True)
        self.db.upsert_equipped_gear(slot="wield", item_key="sword", item_name="a steel sword", keyword="sword", score=10.0)
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("active_hunt_target", "orc thief")
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=6,
            hp_cur=80,
            hp_max=80,
            resource_type="mana",
            resource_cur=60,
            resource_max=60,
            mv_cur=100,
            mv_max=100,
            room_vnum=200,
            room_title="Town Square",
            room_area="Crossroads",
            room_key=r200,
            prompt_verified=1,
            prompt_has_vnum=1,
            practice_points=0,
        )
        stack["orch"].start("#botstart")

        asyncio.run(stack["orch"].step_once())  # Travel to #202
        st_mid = self.db.get_character_state()
        self.assertEqual(int(st_mid["room_vnum"]), 202)
        self.assertEqual(self.db.get_kv("active_hunt_keyword"), "thief")

        asyncio.run(stack["orch"].step_once())  # Fight in #202
        self.assertIn("kill thief", sent)
        self.assertNotIn("kill orc thief", sent)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) AS c FROM kill_history").fetchone()["c"], 1)

    def test_03_unknown_spawn_frontier_discovery_and_where_gated(self) -> None:
        """Unknown spawn discovers across exits; `where` runs ONLY when verified in command_registry."""
        world = {"vnum": 300, "rooms": {
            300: ("Forest Trail", "Greenwood", {"north": 301}, []),
            301: ("Dense Thicket", "Greenwood", {"south": 300}, ["A forest boar"]),
        }}
        sent: list[str] = []
        stack: dict[str, Any] = {}

        def render(v: int) -> list[str]:
            t, a, ex, mobs = world["rooms"][v]
            lines = [t, "Tall pines.", f"[Exits: {' '.join(ex.keys())}]"]
            for m in mobs:
                lines.append(f"{m} is standing here.")
            lines.append(f"[BOT|90/90hp 50/50m 0/0bp 100/100mv 0 0/1000 day Room:<#{v}>] >")
            return lines

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            low = cmd.strip().lower()
            v = world["vnum"]
            if low == "where":
                lines = [
                    "Players near you in Greenwood:",
                    "A forest boar    Dense Thicket",
                    render(v)[-1],
                ]
            elif low in ("north", "south"):
                nxt = world["rooms"][v][2].get(low)
                if nxt is None:
                    lines = ["Alas, you cannot go that way.", render(v)[-1]]
                else:
                    world["vnum"] = nxt
                    lines = render(nxt)
            elif low == "look":
                lines = render(v)
            else:
                lines = ["Ok.", render(v)[-1]]
            for ln in lines:
                stack["combat"].feed_line(ln)
            return lines

        stack.update(_build_stack(self.db, transport, self.clock))
        r300 = self.db.upsert_room(300, "Forest Trail", "Greenwood", visited=True)
        self.db.upsert_room_exit(from_room_key=r300, direction="north")
        self.db.update_character_vitals(
            char_name="Doran",
            class_name="Warrior",
            level=8,
            hp_cur=90,
            hp_max=90,
            room_vnum=300,
            room_key=r300,
            room_area="Greenwood",
            prompt_verified=1,
            prompt_has_vnum=1,
        )

        # Unverified `where` must NOT send command
        res_unverified = asyncio.run(stack["hunting"].query_where_targets("forest boar"))
        self.assertEqual(res_unverified, [])
        self.assertNotIn("where", sent)

        # Verified `where` parses mob_areas cleanly
        self.db.upsert_command_registry(command_name="where", category="info", help_verified=True)
        res_verified = asyncio.run(stack["hunting"].query_where_targets("forest boar"))
        self.assertTrue(any(r["mob_name"] == "A forest boar" and r["area"] == "Greenwood" for r in res_verified))
        areas = self.db.get_mob_areas("A forest boar")
        self.assertTrue(any(a["area"] == "Greenwood" for a in areas))

        # Active discovery steps north to #301 and records confirmed spawn
        plan = stack["hunting"].plan_target_acquisition("forest boar", self.db.get_character_state())
        self.assertEqual(plan["action"], "discover_mob")
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("active_hunt_target", "forest boar")
        self.db.upsert_equipped_gear(slot="wield", item_key="axe", item_name="an iron axe", keyword="axe", score=8.0)
        self.db.upsert_skill("Warrior", "Spell", 1, "cure light", 90)
        self.db.upsert_character_skill(char_name="Doran", class_name="Warrior", skill_type="Spell", skill_name="cure light", unlocked_level=1, current_pct=90, adept_pct=90, category="heal", practice_verified=True)
        self.db.upsert_character_skill(char_name="Kael", class_name="Warrior", skill_type="Spell", skill_name="cure light", unlocked_level=1, current_pct=90, adept_pct=90, category="heal", practice_verified=True)
        self.db.upsert_character_skill(char_name="Doran", class_name="Warrior", skill_type="Spell", skill_name="cure light", unlocked_level=1, current_pct=90, adept_pct=90, category="heal", practice_verified=True)
        stack["orch"].start("#botstart")
        asyncio.run(stack["orch"].step_once())

        spawns = self.db.get_mob_spawns(mob_name="forest boar")
        self.assertTrue(any(s["room_vnum"] == 301 and s["state"] == "confirmed_present" for s in spawns))

    def test_04_mob_absent_on_arrival_updates_state_preserves_history_and_tries_alternate_spawn(self) -> None:
        """Empty known spawn marks absent_or_killed without wiping history and moves to 2nd spawn."""
        world_v = {"v": 400}
        rooms = {
            400: ("Keep Gate", "Hobgoblin Keep", {"north": 401, "east": 402}, []),
            401: ("Empty Watchpost", "Hobgoblin Keep", {"south": 400}, []),  # mob absent!
            402: ("Busy Barracks", "Hobgoblin Keep", {"west": 400}, ["An orc thief"]),  # mob present!
        }
        stack: dict[str, Any] = {}

        def render(v: int) -> list[str]:
            t, a, ex, mobs = rooms[v]
            lines = [t, "Stone walls.", f"[Exits: {' '.join(ex.keys())}]"]
            for m in mobs:
                lines.append(f"{m} is standing here.")
            lines.append(f"[BOT|100/100hp 80/80m 0/0bp 100/100mv 0 0/1000 day Room:<#{v}>] >")
            return lines

        async def transport(cmd: str) -> list[str]:
            low = cmd.strip().lower()
            v = world_v["v"]
            if low in ("north", "south", "east", "west"):
                nxt = rooms[v][2].get(low)
                if nxt is None:
                    lines = ["Alas, you cannot go that way.", render(v)[-1]]
                else:
                    world_v["v"] = nxt
                    lines = render(nxt)
            elif low == "consider thief":
                lines = ["An orc thief is weak.", render(v)[-1]]
            elif low == "kill thief":
                rooms[402][3].clear()
                lines = ["An orc thief is DEAD!!", "You receive 100 experience points.", render(v)[-1]]
            else:
                lines = render(v)
            if not low.startswith("kill "):
                for ln in lines:
                    stack["combat"].feed_line(ln)
            return lines

        stack.update(_build_stack(self.db, transport, self.clock))
        r400 = self.db.upsert_room(400, "Keep Gate", "Hobgoblin Keep", visited=True)
        r401 = self.db.upsert_room(401, "Empty Watchpost", "Hobgoblin Keep", visited=True)
        r402 = self.db.upsert_room(402, "Busy Barracks", "Hobgoblin Keep", visited=True)
        self.db.upsert_room_exit(from_room_key=r400, direction="north", to_room_key=r401, to_vnum=401, verified=True)
        self.db.upsert_room_exit(from_room_key=r401, direction="south", to_room_key=r400, to_vnum=400, verified=True)
        self.db.upsert_room_exit(from_room_key=r400, direction="east", to_room_key=r402, to_vnum=402, verified=True)
        self.db.upsert_room_exit(from_room_key=r402, direction="west", to_room_key=r400, to_vnum=400, verified=True)

        # r401 has higher initial seen_count so bot checks it first, finds it empty, then visits r402
        self.db.record_mob_spawn("An orc thief", r401, 401, "Hobgoblin Keep", state="confirmed_present")
        self.db.record_mob_spawn("An orc thief", r401, 401, "Hobgoblin Keep", state="confirmed_present")
        self.db.record_mob_spawn("An orc thief", r402, 402, "Hobgoblin Keep", state="confirmed_present")
        self.db.upsert_skill("Warrior", "Spell", 1, "cure light", 90)
        self.db.upsert_equipped_gear(slot="wield", item_key="sword", item_name="a sword", keyword="sword", score=5.0)
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("active_hunt_target", "orc thief")
        self.db.update_character_vitals(
            char_name="Kael",
            class_name="Warrior",
            level=6,
            hp_cur=100,
            hp_max=100,
            resource_type="mana",
            resource_cur=80,
            resource_max=80,
            mv_cur=100,
            mv_max=100,
            room_vnum=400,
            room_key=r400,
            room_area="Hobgoblin Keep",
            prompt_verified=1,
            prompt_has_vnum=1,
            practice_points=0,
        )
        stack["orch"].start("#botstart")

        asyncio.run(stack["orch"].step_once())  # Goes to r401, finds absent
        sp_401 = [s for s in self.db.get_mob_spawns(room_key=r401) if "orc thief" in s["mob_name"].lower()][0]
        self.assertEqual(sp_401["state"], "absent_or_killed")
        self.assertGreaterEqual(int(sp_401["absent_count"]), 1)

        asyncio.run(stack["orch"].step_once())  # Reroutes to r402
        self.assertEqual(int(self.db.get_character_state()["room_vnum"]), 402)
        asyncio.run(stack["orch"].step_once())  # Kills orc thief in r402
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) AS c FROM kill_history").fetchone()["c"], 1)

    def test_05_and_06_respawn_timing_learning_and_multi_spawn_circuit_prioritization(self) -> None:
        """Killed spawn learns empirical respawn interval; circuit prioritizes due/present over cooling spawns."""
        r_hub = self.db.upsert_room(500, "Crossroad Hub", "Knat", visited=True)
        r_a = self.db.upsert_room(501, "Room A Cooling", "Knat", visited=True)
        r_b = self.db.upsert_room(502, "Room B Midway", "Knat", visited=True)
        r_c = self.db.upsert_room(503, "Room C Due", "Knat", visited=True)
        self.db.upsert_room_exit(from_room_key=r_hub, direction="north", to_room_key=r_a, to_vnum=501, verified=True)
        self.db.upsert_room_exit(from_room_key=r_hub, direction="east", to_room_key=r_b, to_vnum=502, verified=True)
        self.db.upsert_room_exit(from_room_key=r_b, direction="east", to_room_key=r_c, to_vnum=503, verified=True)

        stack = _build_stack(self.db, lambda _c: asyncio.sleep(0, result=[]), self.clock)
        self.db.update_character_vitals(char_name="Doran", class_name="Warrior", level=5, room_vnum=500, room_key=r_hub, room_area="Knat")

        # Observe spawn in r_a, kill it, advance 60s, re-observe -> learns ~60s respawn
        self.db.record_mob_spawn("a cellar rat", r_a, 501, "Knat", state="confirmed_present", now_utc=self.clock())
        self.db.record_mob_absent_or_killed("a cellar rat", r_a, reason="killed", now_utc=self.clock())
        self.clock.advance(60.0)
        self.db.record_mob_spawn("a cellar rat", r_a, 501, "Knat", source="room_look", state="confirmed_present", now_utc=self.clock())

        sp_a = self.db.get_mob_spawns(room_key=r_a)[0]
        self.assertEqual(sp_a["state"], "respawn_confirmed")
        self.assertEqual(int(sp_a["respawn_sample_count"]), 1)
        self.assertAlmostEqual(float(sp_a["observed_respawn_interval_sec"]), 60.0, delta=0.5)
        self.assertGreaterEqual(float(sp_a["respawn_confidence"]), 0.25)

        # Now kill r_a again (starts cooling for ~60s), while r_c was killed 90s ago (due!)
        self.db.record_mob_absent_or_killed("a cellar rat", r_a, reason="killed", now_utc=self.clock())
        self.db.record_mob_spawn("a cellar rat", r_c, 503, "Knat", state="confirmed_present", now_utc=self.clock() - 90.0)
        self.db.record_mob_absent_or_killed("a cellar rat", r_c, reason="killed", now_utc=self.clock() - 80.0)

        acq = stack["hunting"].plan_target_acquisition("cellar rat", self.db.get_character_state())
        self.assertEqual(acq["action"], "move_to_mob_room")
        self.assertEqual(acq["room_key"], r_c, "Circuit must pick due Room C instead of just-killed cooling Room A")

    def test_07_unreachable_room_blacklists_and_reroutes_without_infinite_loop(self) -> None:
        """Blocked exit blacklists first destination temporarily and immediately routes to second spawn."""
        world_v = {"v": 600}
        rooms = {
            600: ("Start", "Ruins", {"east": 602}, []),
            602: ("East Crypt", "Ruins", {"west": 600}, ["a skeleton"]),
        }
        sent: list[str] = []
        stack: dict[str, Any] = {}

        def render(v: int) -> list[str]:
            t, a, ex, mobs = rooms[v]
            lines = [t, "Old stones.", f"[Exits: {' '.join(ex.keys())}]"]
            for m in mobs:
                lines.append(f"{m} is standing here.")
            lines.append(f"[BOT|100/100hp 50/50m 0/0bp 100/100mv 0 0/1000 day Room:<#{v}>] >")
            return lines

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            low = cmd.strip().lower()
            v = world_v["v"]
            if low == "north" and v == 600:
                lines = ["Alas, you cannot go that way.", render(v)[-1]]
            elif low in ("east", "west"):
                nxt = rooms[v][2].get(low)
                if nxt is None:
                    lines = ["Alas, you cannot go that way.", render(v)[-1]]
                else:
                    world_v["v"] = nxt
                    lines = render(nxt)
            else:
                lines = render(v)
            for ln in lines:
                stack["combat"].feed_line(ln)
            return lines

        stack.update(_build_stack(self.db, transport, self.clock))
        r600 = self.db.upsert_room(600, "Start", "Ruins", visited=True)
        r601 = self.db.upsert_room(601, "Broken Stair", "Ruins", visited=True)
        r602 = self.db.upsert_room(602, "East Crypt", "Ruins", visited=True)
        self.db.upsert_room_exit(from_room_key=r600, direction="north", to_room_key=r601, to_vnum=601, verified=True)
        self.db.upsert_room_exit(from_room_key=r600, direction="east", to_room_key=r602, to_vnum=602, verified=True)
        self.db.record_mob_spawn("a skeleton", r601, 601, "Ruins", state="confirmed_present")
        self.db.record_mob_spawn("a skeleton", r601, 601, "Ruins", state="confirmed_present")
        self.db.record_mob_spawn("a skeleton", r602, 602, "Ruins", state="confirmed_present")
        self.db.upsert_skill("Warrior", "Spell", 1, "cure light", 90)
        self.db.upsert_equipped_gear(slot="wield", item_key="sword", item_name="a sword", keyword="sword", score=5.0)
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("active_hunt_target", "skeleton")
        self.db.update_character_vitals(
            char_name="Doran",
            class_name="Warrior",
            level=7,
            hp_cur=100,
            hp_max=100,
            resource_type="mana",
            resource_cur=50,
            resource_max=50,
            mv_cur=100,
            mv_max=100,
            room_vnum=600,
            room_key=r600,
            room_area="Ruins",
            prompt_verified=1,
            prompt_has_vnum=1,
            practice_points=0,
        )
        stack["orch"].start("#botstart")

        asyncio.run(stack["orch"].step_once())  # Attempts north -> fails -> marks r601 unreachable
        self.assertTrue(stack["hunting"].is_room_temporarily_unreachable(r601))

        asyncio.run(stack["orch"].step_once())  # Reroutes east -> arrives at #602
        self.assertEqual(int(self.db.get_character_state()["room_vnum"]), 602)
        self.assertEqual(sent.count("north"), 1, "Must not keep retrying failed north exit")

    def test_08_non_cleric_level_progression_and_graduation(self) -> None:
        """Level 15 Warrior graduates away from low-level starter zone to level-matched zone."""
        r_low = self.db.upsert_room(700, "Rabbit Meadow", "Starter Plains", visited=True)
        r_mid = self.db.upsert_room(701, "Ogre Ridge", "Highland Pass", visited=True)
        self.db.upsert_room_exit(from_room_key=r_low, direction="north", to_room_key=r_mid, to_vnum=701, verified=True)
        self.db.upsert_room_exit(from_room_key=r_mid, direction="south", to_room_key=r_low, to_vnum=700, verified=True)
        self.db.upsert_area("Starter Plains", "Starter Plains", rec_min_level=1, rec_max_level=5, avg_mob_level=3)
        self.db.upsert_area("Highland Pass", "Highland Pass", rec_min_level=12, rec_max_level=20, avg_mob_level=16)
        self.db.record_mob_spawn("a hill ogre", r_mid, 701, "Highland Pass", state="confirmed_present")

        stack = _build_stack(self.db, lambda _c: asyncio.sleep(0, result=[]), self.clock, with_learning=True)
        self.db.upsert_equipped_gear(slot="wield", item_key="greatsword", item_name="a steel greatsword", keyword="sword", score=25.0)
        self.db.upsert_skill("Warrior", "Spell", 1, "cure light", 95)
        self.db.upsert_character_skill(char_name="Thrain", class_name="Warrior", skill_type="Spell", skill_name="cure light", unlocked_level=1, current_pct=95, adept_pct=95, category="heal", practice_verified=True)
        self.db.set_kv("bootstrap_done", True)
        self.db.update_character_vitals(
            char_name="Thrain",
            class_name="Warrior",
            level=15,
            hp_cur=280,
            hp_max=280,
            resource_type="mana",
            resource_cur=90,
            resource_max=90,
            mv_cur=150,
            mv_max=150,
            room_vnum=700,
            room_key=r_low,
            room_area="Starter Plains",
            prompt_verified=1,
            prompt_has_vnum=1,
            practice_points=0,
        )

        plan = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertEqual(plan.task_type, "travel")
        self.assertTrue(
            "Highland Pass" in plan.reason or plan.target == "Highland Pass" or plan.target == r_mid,
            f"Expected graduation to Highland Pass, got {plan}",
        )

    def test_09_survival_interruption_recovers_and_resumes_hunt(self) -> None:
        """Low HP/hunger/thirst interrupts travel/hunt cleanly, then bot resumes moving to target."""
        world_v = {"v": 800, "hp": 12, "hungry": True, "thirsty": True}
        sent: list[str] = []
        stack: dict[str, Any] = {}

        async def transport(cmd: str) -> list[str]:
            sent.append(cmd)
            low = cmd.strip().lower()
            if low == "eat ration":
                world_v["hungry"] = False
                lines = ["You eat a dry ration. You feel full.", f"[BOT|{world_v['hp']}/100hp 80/80m 0/0bp 100/100mv 0 0/1000 day Room:<#800>] >"]
            elif low == "drink skin":
                world_v["thirsty"] = False
                lines = ["You drink water from a waterskin. Your thirst is quenched.", f"[BOT|{world_v['hp']}/100hp 80/80m 0/0bp 100/100mv 0 0/1000 day Room:<#800>] >"]
            elif low in ("cast 'cure light'", "rest"):
                world_v["hp"] = 100
                self.db.update_character_vitals(hp_cur=100)
                lines = ["You feel better!", "[BOT|100/100hp 70/80m 0/0bp 100/100mv 0 0/1000 day Room:<#800>] >"]
            elif low == "north":
                world_v["v"] = 801
                lines = ["Hunting Ground", "[Exits: south]", "A grey wolf is standing here.", "[BOT|100/100hp 70/80m 0/0bp 100/100mv 0 0/1000 day Room:<#801>] >"]
            elif low in ("inventory", "inv", "i"):
                lines = ["You are carrying:", "  a dry ration", "  a waterskin"]
            else:
                lines = ["Ok."]
            for ln in lines:
                stack["combat"].feed_line(ln)
            return lines

        stack.update(_build_stack(self.db, transport, self.clock))
        r800 = self.db.upsert_room(800, "Camp", "Woods", visited=True)
        r801 = self.db.upsert_room(801, "Hunting Ground", "Woods", visited=True)
        self.db.upsert_room_exit(from_room_key=r800, direction="north", to_room_key=r801, to_vnum=801, verified=True)
        self.db.record_mob_spawn("A grey wolf", r801, 801, "Woods", state="confirmed_present")
        self.db.set_inventory_snapshot(["a dry ration", "a waterskin"])
        self.db.upsert_food_item("a dry ration", "ration", "test_seed")
        self.db.upsert_consumable(item_key="ration_1", item_name="a dry ration", keyword="ration", item_type="food", role="food", count=1, identified=True)
        self.db.upsert_consumable(item_key="skin_1", item_name="a waterskin", keyword="skin", item_type="drink container", role="water", count=1, identified=True)
        self.db.upsert_skill("Cleric", "Spell", 1, "cure light", 95)
        self.db.upsert_equipped_gear(slot="wield", item_key="mace", item_name="a mace", keyword="mace", score=5.0)
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("active_hunt_target", "grey wolf")
        self.db.update_character_vitals(
            char_name="Seraphina",
            class_name="Cleric",
            level=6,
            hp_cur=12,
            hp_max=100,
            resource_type="mana",
            resource_cur=80,
            resource_max=80,
            mv_cur=100,
            mv_max=100,
            room_vnum=800,
            room_key=r800,
            room_area="Woods",
            prompt_verified=1,
            prompt_has_vnum=1,
            practice_points=0,
        )
        stack["combat"].hunger_pending = True
        stack["combat"].thirst_pending = True
        stack["orch"].start("#botstart")

        for _ in range(4):
            asyncio.run(stack["orch"].step_once())
            self.clock.advance(2.0)

        self.assertFalse(stack["combat"].hunger_pending)
        self.assertFalse(stack["combat"].thirst_pending)
        self.assertEqual(int(self.db.get_character_state()["hp_cur"]), 100)
        self.assertEqual(int(self.db.get_character_state()["room_vnum"]), 801)

    def test_10_persistence_reopen_empirical_learning_command_gate_and_botstop(self) -> None:
        """DB migration/reopen retains spawns & areas; empirical XP updates target ranking; #botstop halts immediately."""
        r900 = self.db.upsert_room(900, "Meadow", "Vale", visited=True)
        self.db.record_mob_spawn("a nimble fox", r900, 900, "Vale", state="confirmed_present", now_utc=1000.0)
        self.db.record_mob_absent_or_killed("a nimble fox", r900, reason="killed", now_utc=1000.0)
        self.db.record_mob_spawn("a nimble fox", r900, 900, "Vale", state="confirmed_present", now_utc=1075.0)
        self.db.record_mob_area_inhabitant("a nimble fox", "Vale", source="where", confidence=0.55)
        self.db.record_kill("a slow slug", r900, 900, "Vale", xp_gained=20, time_to_kill_sec=10.0)
        self.db.record_kill("a nimble fox", r900, 900, "Vale", xp_gained=180, time_to_kill_sec=4.0)
        self.db.close()

        reopened = BotDatabase(self.db_path)
        self.db = reopened
        sp = reopened.get_mob_spawns(mob_name="nimble fox")
        self.assertEqual(len(sp), 1)
        self.assertEqual(sp[0]["state"], "respawn_confirmed")
        self.assertAlmostEqual(float(sp[0]["observed_respawn_interval_sec"]), 75.0, delta=0.5)
        self.assertTrue(any(a["area"] == "Vale" for a in reopened.get_mob_areas("nimble fox")))

        stack = _build_stack(reopened, lambda _c: asyncio.sleep(0, result=[]), self.clock, with_learning=True)
        ranked = stack["learning"].rank_targets_by_xp_per_minute(player_level=5)
        self.assertEqual(ranked[0]["mob_name"], "a nimble fox")

        # #botstop engages kill switch immediately & CommandGate refuses subsequent sends
        stack["orch"].start("#botstart")
        self.assertFalse(stack["orch"].is_stopped())
        stack["stopped"]["v"] = True
        stack["orch"].stop("#botstop")
        self.assertTrue(stack["orch"].is_stopped())
        step_res = asyncio.run(stack["orch"].step_once())
        self.assertFalse(step_res["executed"])


    def test_11_low_level_keep_frontier_precedes_remote_zone_relocation(self) -> None:
        """From #1605, use safe west Cartobot frontier and reject danger north."""
        current = self.db.upsert_room(
            1605,
            "Southeast Outer Courtyard",
            "Hobgoblin Keep",
            description="The southeast courtyard opens onto the keep.",
            exits_raw="Exits: north east west",
            visited=True,
        )
        self.db.upsert_area(
            "Hobgoblin Keep",
            raw_line="(avg mob level 11, recommended 1-5)",
            level_range="1-5",
            avg_mob_level=11,
            rec_min_level=1,
            rec_max_level=5,
        )
        self.db.upsert_cartobot_room(
            vnum=1604,
            name="Southern Outer Courtyard",
            area="Hobgoblin Keep",
            flags="",
            visits=7160,
            raw_exits="north east south west",
        )
        self.db.upsert_cartobot_room(
            vnum=1606,
            name="Northeast Outer Courtyard",
            area="Hobgoblin Keep",
            flags="danger",
            visits=2772,
            raw_exits="south west",
        )
        self.db.upsert_cartobot_exit(from_vnum=1605, direction="west", to_vnum=1604)
        self.db.upsert_cartobot_exit(from_vnum=1605, direction="north", to_vnum=1606)

        self.db.update_character_vitals(
            char_name="Testi",
            class_name="Warrior",
            level=2,
            hp_cur=50,
            hp_max=50,
            resource_type="mana",
            resource_cur=50,
            resource_max=50,
            mv_cur=100,
            mv_max=100,
            room_key=current,
            room_vnum=1605,
            room_title="Southeast Outer Courtyard",
            room_area="Hobgoblin Keep",
            inventory_count=0,
            carrying_max=50,
            practice_points=0,
            train_points=0,
            prompt_verified=1,
            prompt_has_vnum=1,
        )
        self.db.set_kv("bootstrap_done", True)
        self.db.set_kv("starter_chest_processed", True)
        self.db.upsert_equipped_gear(
            slot="wield", item_key="sword", item_name="a steel longsword", keyword="sword", score=20.0
        )
        self.db.upsert_equipped_gear(
            slot="body", item_key="armor", item_name="an iron breastplate", keyword="breastplate", score=10.0
        )
        self.db.upsert_equipped_gear(
            slot="legs", item_key="leggings", item_name="leather leggings", keyword="leggings", score=5.0
        )

        stack = _build_stack(
            self.db,
            lambda _command: asyncio.sleep(0, result=[]),
            self.clock,
        )
        stack["supplies"].needs_restock = lambda: None

        class UnsafeAreaReadiness:
            def evaluate_area_for_mapping(self, _area: str) -> Any:
                return type("Readiness", (), {"safe": False, "reasons": ["avg_mob_level_too_high"]})()

        stack["planner"].area_readiness = UnsafeAreaReadiness()
        remote_fallback_calls: list[str] = []

        def remote_zone(_state: dict[str, Any]) -> dict[str, Any]:
            remote_fallback_calls.append("Abandoned City of Calis")
            return {
                "action": "relocate_zone",
                "area": "Abandoned City of Calis",
                "path": [],
            }

        stack["hunting"].find_best_hunting_zone_or_room = remote_zone
        planned = stack["planner"].plan_next_task(self.db.get_character_state())
        self.assertEqual(planned.task_type, "travel", planned)
        self.assertEqual((planned.metadata or {}).get("action"), "relocate_zone", planned)
        frontier = (planned.metadata or {}).get("starter_keep_frontier") or {}
        self.assertEqual(frontier.get("vnum"), 1604)
        self.assertEqual((planned.metadata or {}).get("path")[0][0], "west")
        self.assertNotEqual(frontier.get("vnum"), 1606)
        self.assertEqual(remote_fallback_calls, [])




if __name__ == "__main__":
    unittest.main()
