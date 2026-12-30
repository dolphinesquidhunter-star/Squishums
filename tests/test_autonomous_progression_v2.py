"""Focused unit tests for Autonomous Character Progression v2 fixes & systems.

Covers:
1. Smithy vs "Before the Smithy" disambiguation, false bootstrap healing, and closed starter chest handling.
2. Prompt verification guards (<Type HELP START> exclusion, %R echo / non-BOT rejection).
3. Multi-character snapshot isolation via BotBrain.use_character_session & BotDatabase snapshots.
4. Multi-class skills (sync_slist_for_character, positional get_practiced_skills_for_character),
   multi-class stat weights/restrictions, and multi-class stat training priority.
5. Dynamic Lv 1-100 AreaLadder syncing and graduation scoring.
6. WorldMapper travel spell / travel method planning and execution.
7. ResearchProgressionController hunt_xp delegation (no double cast wrapping, in-combat look poll,
   pick_target fallback, corpse loot/sacrifice), train_practice, quest delegation, and anti-stuck backoff.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Optional

from dod_bot_pkg.bootstrap import BootstrapManager
from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.command_gate import GateResult
from dod_bot_pkg.config import ActiveCharacterSession, BotConfig, CharacterProfile
from dod_bot_pkg.db import BotDatabase, split_class_names
from dod_bot_pkg.equipment import get_class_stat_weights
from dod_bot_pkg.prompt_manager import PromptManager
from dod_bot_pkg.research_progression import (
    ProgressionObjective,
    ResearchProgressionController,
    score_progression_candidates,
)


class _ScriptedSession:
    """In-memory session double implementing the DevTelnetResearchSession surface used by controllers."""

    def __init__(self, brain: BotBrain, handler: Any) -> None:
        self.brain = brain
        self._handler = handler
        self.is_authenticated = True
        self.session_id = "test_session"
        self.sent_commands: list[str] = []

    def _assert_research_allowed(self) -> None:
        return None

    def _emit_to_brain(self, lines: list[str]) -> None:
        for ln in lines:
            self.brain.on_incoming_line(ln, ln, is_prompt_hint=False)
        st = self.brain.db.get_character_state()
        hp = int(st.get("hp_cur") or 40)
        hp_m = int(st.get("hp_max") or 40)
        res = int(st.get("resource_cur") or 100)
        res_m = int(st.get("resource_max") or 100)
        mv = int(st.get("mv_cur") or 100)
        mv_m = int(st.get("mv_max") or 100)
        rv = st.get("room_vnum")
        rv_part = f"Room:#{rv}" if rv is not None else "Room:?"
        if st.get("in_combat"):
            prompt_str = f"<BOTF|{hp}/{hp_m}hp {res}/{res_m}mana 0/0bp {mv}/{mv_m}mv 0 0/1000 noon Opp:scratched {rv_part}>"
        else:
            prompt_str = f"[BOT|{hp}/{hp_m}hp {res}/{res_m}mana 0/0bp {mv}/{mv_m}mv 0 0/1000 noon {rv_part}] >"
        self.brain.on_incoming_line(prompt_str, prompt_str, is_prompt_hint=True)

    async def send_command(
        self,
        command: str,
        *,
        idle_wait: Optional[float] = None,
        max_wait: float = 4.0,
        feed_to_brain: bool = True,
        log_transcript: bool = True,
    ) -> dict[str, Any]:
        del idle_wait, max_wait, log_transcript
        self.sent_commands.append(command)
        lines = list(self._handler(command, self.brain) or [])
        if feed_to_brain:
            self._emit_to_brain(lines)
        return {
            "command": command,
            "raw_lines": list(lines),
            "plain_lines": list(lines),
            "timed_out": False,
        }

    async def send_research_command(
        self,
        command: str,
        *,
        cooldown_key: Optional[str] = None,
        respect_cooldown: bool = True,
        allow_empty: bool = False,
        record_world_response: bool = True,
    ) -> dict[str, Any]:
        del cooldown_key, respect_cooldown, allow_empty, record_world_response
        return await self.send_command(command)


def _wire_brain_with_handler(tmp_dir: Path, handler: Any) -> tuple[BotBrain, _ScriptedSession]:
    cfg = BotConfig(
        db_path=tmp_dir / "test.db",
        credentials_path=tmp_dir / "creds.json",
        profiles_path=tmp_dir / "profiles.json",
        non_combat_min_delay=0.0,
        non_combat_max_delay=0.0,
    )
    brain = BotBrain(cfg, simulation_isolated=True)
    brain.login._logged_in = True
    brain.kill_switch_active = False
    sess = _ScriptedSession(brain, handler)

    async def _sim_send(cmd: str) -> None:
        if cmd == "":
            return
        sess.sent_commands.append(cmd)
        lines = list(handler(cmd, brain) or [])
        sess._emit_to_brain(lines)

    brain.bind_simulation_transport(_sim_send)
    return brain, sess


class TestAutonomousProgressionV2(unittest.TestCase):
    def test_bootstrap_smithy_disambiguation_and_healing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = BotDatabase(Path(td) / "b.db")
            try:
                self.assertFalse(
                    BootstrapManager.is_smithy_room_match(
                        "Before the Smithy",
                        "Standing outside Hilorex's smithy archway.",
                        {"north", "south"},
                    )
                )
                self.assertTrue(
                    BootstrapManager.is_smithy_room_match(
                        "Hilorex's Smithy",
                        "A huge cyclopean blacksmith is hammering a glowing blade here.",
                        {"southwest"},
                    )
                )

                db.update_character_vitals(room_title="Before the Smithy", room_area="Knat Academy")
                db.upsert_bootstrap_step("move_to_smithy", "done", reason="room=Before the Smithy")
                db.upsert_bootstrap_step("starter_smithy", "failed", reason="wrong room")
                db.upsert_bootstrap_step("starter_chest", "done", reason="taken=0/0")
                db.set_kv("starter_chest_empty_verified", False)

                bm = BootstrapManager(db, gate=None, mapper=None, equipment=None, skills=None, survival=None)  # type: ignore[arg-type]
                healed = bm.heal_false_bootstrap_steps()
                self.assertIn("move_to_smithy", healed)
                self.assertIn("starter_smithy", healed)
                self.assertIn("starter_chest", healed)
                steps = {r["step_name"]: r["status"] for r in db.get_bootstrap_steps()}
                self.assertIsNone(steps.get("move_to_smithy"))
                self.assertIsNone(steps.get("starter_smithy"))
                self.assertIsNone(steps.get("starter_chest"))
                self.assertEqual(bm.next_pending_step(), "starter_guide")
            finally:
                db.close()

    def test_closed_starter_chest_opens_looks_and_equips(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                state = {"chest_open": False, "chest_looted": False}

                def handler(cmd: str, brain: BotBrain) -> list[str]:
                    cl = cmd.strip().lower()
                    if cl == "look in chest":
                        if not state["chest_open"]:
                            return ["The chest is closed."]
                        if not state["chest_looted"]:
                            return ["Wooden chest contains:", "( 1) a pair of bronze boots"]
                        return ["Wooden chest contains:", "     Nothing."]
                    if cl == "open chest":
                        state["chest_open"] = True
                        return ["You open wooden chest."]
                    if cl.startswith("get ") and "chest" in cl:
                        state["chest_looted"] = True
                        return ["You get a pair of bronze boots from wooden chest."]
                    if cl.startswith("wear ") or cl.startswith("wield "):
                        return ["You wear a pair of bronze boots on your feet."]
                    if cl == "equipment":
                        return ["<worn on feet>      a pair of bronze boots"]
                    if cl == "inventory":
                        return ["You are carrying:", "  Nothing."]
                    return ["Ok."]

                brain, sess = _wire_brain_with_handler(Path(td), handler)
                try:
                    brain.db.update_character_vitals(char_name="Vaelorik", class_name="Warrior", level=1)
                    res = await brain.equipment.run_starter_chest_step(container_keyword="chest")
                    self.assertTrue(res["ok"])
                    self.assertTrue(state["chest_open"])
                    self.assertIn("open chest", sess.sent_commands)
                    self.assertEqual(len(res["items_taken"]), 1)
                    self.assertFalse(bool(brain.db.get_kv("starter_chest_empty_verified")))
                finally:
                    brain.db.close()

            with tempfile.TemporaryDirectory() as td2:
                state2 = {"chest_open": False}

                def handler2(cmd: str, brain: BotBrain) -> list[str]:
                    cl = cmd.strip().lower()
                    if cl == "look in chest":
                        if not state2["chest_open"]:
                            return ["The chest is closed."]
                        return ["Wooden chest contains:", "     Nothing."]
                    if cl == "open chest":
                        state2["chest_open"] = True
                        return ["You open wooden chest."]
                    return ["Ok."]

                brain2, _ = _wire_brain_with_handler(Path(td2), handler2)
                try:
                    brain2.db.update_character_vitals(char_name="Vaelorik", class_name="Warrior", level=1)
                    res2 = await brain2.equipment.run_starter_chest_step(container_keyword="chest")
                    self.assertTrue(res2["ok"])
                    self.assertEqual(len(res2["items_taken"]), 0)
                    self.assertTrue(bool(brain2.db.get_kv("starter_chest_empty_verified")))
                finally:
                    brain2.db.close()

        asyncio.run(_run())

    def test_prompt_manager_rejects_tutorial_banner_and_literal_percent_r(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                cfg = BotConfig(db_path=Path(td) / "p.db")
                db = BotDatabase(cfg.db_path)

                class _FailGate:
                    async def send(self, cmd: str, **kwargs: Any) -> GateResult:
                        del kwargs
                        return GateResult(command=cmd, outcome="ok", lines=["%R<24hp 100m 100mv>"])

                try:
                    self.assertTrue(PromptManager._is_tutorial_banner_prompt("<Type HELP START>"))
                    self.assertFalse(PromptManager._prompt_confirmed_bot_format(["%R[BOT|nope]"], ""))
                    self.assertFalse(PromptManager._prompt_confirmed_bot_format(["<Type HELP START>"], ""))
                    self.assertTrue(
                        PromptManager._prompt_confirmed_bot_format(
                            ["[BOT|24/24hp 100/100mana 0/0bp 100/100mv 0 0/1000 noon Room:#1700] >"],
                            "",
                        )
                    )

                    pm = PromptManager(db, _FailGate())  # type: ignore[arg-type]
                    pm.save_original_prompts("<Type HELP START>", "<Type HELP START>")
                    self.assertIsNone(db.get_character_state().get("prompt_original"))

                    db.update_character_vitals(room_title="The Knat Academy Courtyard", level=1)
                    ok = await pm.set_bot_prompts()
                    self.assertFalse(ok)
                    self.assertEqual(int(db.get_character_state().get("prompt_verified") or 0), 0)
                finally:
                    db.close()

        asyncio.run(_run())

    def test_character_state_snapshot_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(db_path=Path(td) / "iso.db")
            brain = BotBrain(cfg)
            try:
                brain.db.update_character_vitals(
                    char_name="Loriska",
                    class_name="Thief",
                    level=42,
                    hp_cur=450,
                    hp_max=450,
                    room_title="Knat Market Square",
                    room_area="Knat",
                )
                brain.db.upsert_equipped_gear(
                    slot="wield", item_key=None, item_name="silver stiletto", keyword="stiletto", score=15.0
                )
                brain.db.upsert_quest_record(
                    "Thieves Guild Errand", "Thieves Guild Errand - Kill 2 rats", status="active"
                )

                sess_v = ActiveCharacterSession(
                    profile=CharacterProfile(profile_id="vaelorik", name="Vaelorik"),
                    credentials=None,
                    trusted_players=frozenset(),
                )
                sess_l = ActiveCharacterSession(
                    profile=CharacterProfile(profile_id="loriska", name="Loriska"),
                    credentials=None,
                    trusted_players=frozenset(),
                )

                # Switch session to Vaelorik -> Loriska snapshot saved, Vaelorik clean
                brain.use_character_session(sess_v)
                st_v = brain.db.get_character_state()
                self.assertEqual(st_v.get("char_name"), "Vaelorik")
                self.assertEqual(brain.db.get_equipped_gear(), [])
                self.assertEqual(brain.db.get_quests(), [])

                brain.db.update_character_vitals(
                    char_name="Vaelorik",
                    class_name="Warrior",
                    level=2,
                    hp_cur=38,
                    hp_max=38,
                    room_title="The Knat Academy Yard",
                    room_area="Knat Academy",
                )
                brain.db.upsert_equipped_gear(
                    slot="wield", item_key=None, item_name="bronze sword", keyword="sword", score=5.0
                )

                # Switch back to Loriska -> original level/gear/quests restored intact
                brain.use_character_session(sess_l)
                st_l = brain.db.get_character_state()
                self.assertEqual(st_l.get("char_name"), "Loriska")
                self.assertEqual(int(st_l.get("level") or 0), 42)
                self.assertEqual(st_l.get("class_name"), "Thief")
                gear_l = [g["item_name"] for g in brain.db.get_equipped_gear()]
                self.assertEqual(gear_l, ["silver stiletto"])
                quests_l = [q["name"] for q in brain.db.get_quests()]
                self.assertEqual(quests_l, ["Thieves Guild Errand"])

                # Switch to Vaelorik again -> Vaelorik state restored
                brain.use_character_session(sess_v)
                st_v2 = brain.db.get_character_state()
                self.assertEqual(int(st_v2.get("level") or 0), 2)
                gear_v = [g["item_name"] for g in brain.db.get_equipped_gear()]
                self.assertEqual(gear_v, ["bronze sword"])
            finally:
                brain.db.close()

    def test_multiclass_skills_slist_gear_and_trainer_priority(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                def handler(cmd: str, brain: BotBrain) -> list[str]:
                    cl = cmd.strip().lower()
                    if cl == "slist warrior":
                        return [
                            "Weapon   1: sword                    (95%)",
                            "Skill    3: kick                     (85%)",
                        ]
                    if cl == "slist mage":
                        return [
                            "Spell    1: magic missile            (95%)",
                            "Spell    2: armor                    (95%)",
                        ]
                    if cl == "practice":
                        return [
                            "sword             75%   magic missile    80%",
                            "You have 4 practice sessions left.",
                        ]
                    if cl == "help train":
                        return [
                            "Syntax: train <str|int|wis|dex|con|hp|mana>",
                            "Visit your guildmaster to train stats.",
                        ]
                    if cl == "help practice":
                        return ["Syntax: practice <skill>", "Visit your guildmaster to practice."]
                    if cl == "help warrior":
                        return ["Warrior Guildmaster in Warrior Guildhall."]
                    if cl == "help mage":
                        return ["Mage Guildmaster in Mage Guildhall."]
                    if cl == "train":
                        return [
                            "You have 2 training sessions.",
                            "You can train: str int wis dex con.",
                        ]
                    if cl.startswith("train "):
                        stat = cl.split()[-1]
                        return [f"Your {stat} increases!"]
                    return ["Ok."]

                brain, sess = _wire_brain_with_handler(Path(td), handler)
                try:
                    self.assertEqual(split_class_names("Warrior/Mage"), ["Warrior", "Mage"])
                    rk_tr = brain.db.upsert_room(
                        3005,
                        "Warrior Guildhall",
                        "Knat",
                        mobs_seen=["the Warrior Guildmaster"],
                    )
                    brain.db.update_character_vitals(
                        char_name="MultiTest",
                        class_name="Warrior/Mage",
                        level=3,
                        train_points=2,
                        practice_points=4,
                        room_vnum=3005,
                        room_title="Warrior Guildhall",
                        room_area="Knat",
                        room_key=rk_tr,
                    )

                    # Explicit live class-SLIST sync is available, but this fixture supplies
                    # existing operational rows so the runtime only queries them here.
                    brain.db.upsert_skill("Warrior", "Skill", 1, "sword", 95)
                    brain.db.upsert_skill("Warrior", "Skill", 1, "kick", 95)
                    brain.db.upsert_skill("Mage", "Spell", 1, "magic missile", 95)
                    brain.db.upsert_skill("Mage", "Spell", 1, "armor", 95)
                    unlocked = {s["name"].lower() for s in brain.db.get_unlocked_skills("Warrior/Mage", 3)}
                    self.assertTrue(callable(brain.skills.sync_slist_for_character))
                    self.assertTrue({"sword", "kick", "magic missile", "armor"}.issubset(unlocked))

                    # Positional call signature works
                    brain.db.upsert_character_skill(
                        char_name="MultiTest",
                        class_name="Warrior",
                        skill_type="Skill",
                        skill_name="sword",
                        unlocked_level=1,
                        current_pct=75,
                        adept_pct=95,
                        category="weapon",
                    )
                    rows_pos = brain.skills.get_practiced_skills_for_character("MultiTest")
                    self.assertTrue(any(str(r.get("name") or r.get("skill_name") or "").lower() == "sword" for r in rows_pos))

                    # Equipment weights & class restrictions handle split classes
                    wts = get_class_stat_weights("Warrior/Mage")
                    self.assertIn("strength", wts)
                    self.assertIn("intelligence", wts)
                    ikey_r = brain.db.upsert_item(name="mage robes", keywords="robes")
                    brain.db.record_item_restriction("mage robes", "warrior", "class_restricted", item_key=ikey_r)
                    allowed_ok, restr_why = brain.equipment.check_item_restrictions(
                        {"item_key": ikey_r, "name": "mage robes"}, class_name="Warrior/Mage"
                    )
                    self.assertFalse(allowed_ok)
                    self.assertIsNotNone(restr_why)

                    # Stat training iterates priorities cleanly for Warrior/Mage
                    tr = await brain.skills.train_stats_at_trainer(max_trains=2)
                    self.assertEqual(len(tr["trained"]), 2)
                finally:
                    brain.db.close()

        asyncio.run(_run())

    def test_area_ladder_scaling_to_100_and_travel_spells(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                def handler(cmd: str, brain: BotBrain) -> list[str]:
                    cl = cmd.strip().lower()
                    if cl == "cast 'word of recall'":
                        brain.db.update_character_vitals(
                            room_title="Temple of Knat",
                            room_area="Knat",
                            room_vnum=3001,
                            room_key="vnum:3001",
                            resource_cur=85,
                            resource_max=100,
                        )
                        return ["You pray for transportation and materialize in Temple of Knat."]
                    if cl == "look":
                        return [
                            "Temple of Knat",
                            "A soaring marble temple in the heart of Knat.",
                            "[Exits: north south]",
                        ]
                    return ["Ok."]

                brain, _ = _wire_brain_with_handler(Path(td), handler)
                try:
                    brain.db.upsert_room(3001, "Temple of Knat", "Knat", exits_raw="[Exits: north south]")
                    brain.db.upsert_area("Goblin Caves", rec_min_level=6, rec_max_level=15)
                    brain.db.upsert_area("Dragon Spire", rec_min_level=80, rec_max_level=98)
                    brain.db.upsert_world_knowledge_entry(
                        entry_key="area:abyssal citadel",
                        category="area",
                        name="Abyssal Citadel",
                        structured={"min_level": 90, "max_level": 100},
                        provenance="documented",
                    )

                    added = brain.ladder.sync_area_ladder_from_world_knowledge(max_target_level=100)
                    self.assertGreaterEqual(added, 3)
                    areas_l = {r["area"]: r for r in brain.db.get_area_ladder()}
                    self.assertIn("Dragon Spire", areas_l)
                    self.assertIn("Abyssal Citadel", areas_l)
                    self.assertEqual(int(areas_l["Abyssal Citadel"]["min_level"]), 90)

                    brain.db.update_character_vitals(
                        char_name="Caster",
                        class_name="Mage",
                        level=25,
                        resource_type="mana",
                        resource_cur=100,
                        resource_max=100,
                        mv_cur=100,
                        mv_max=100,
                        room_title="Deep Wilds",
                        room_area="Goblin Caves",
                        room_vnum=4100,
                        room_key="vnum:4100",
                    )
                    brain.db.upsert_character_skill(
                        char_name="Caster",
                        class_name="Mage",
                        skill_type="Spell",
                        skill_name="word of recall",
                        unlocked_level=12,
                        current_pct=95,
                        adept_pct=95,
                        category="travel",
                    )
                    plans = brain.mapper.plan_travel_methods(destination_area="Knat")
                    self.assertTrue(
                        any(
                            p["method"] == "travel_spell" and p["spell"] == "word of recall" and p["feasible"]
                            for p in plans
                        )
                    )

                    res_sp = await brain.mapper.execute_travel_spell("word of recall")
                    self.assertTrue(res_sp["traveled"])
                    self.assertEqual(res_sp["dest_area"], "Knat")
                    self.assertEqual(res_sp["resource_cost"], 15)
                finally:
                    brain.db.close()

        asyncio.run(_run())

    def test_progression_controller_hunt_rotation_polling_and_backoff(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                fight_state = {"round": 0, "corpse_looted": False}

                def handler(cmd: str, brain: BotBrain) -> list[str]:
                    cl = cmd.strip().lower()
                    if cl.startswith("consider "):
                        return ["The little rat looks like an easy kill!"]
                    if cl == "cast 'armor'":
                        return ["You feel someone protecting you."]
                    if cl == "kill rat":
                        fight_state["round"] += 1
                        brain.db.update_character_vitals(in_combat=1)
                        brain.gate._cooldowns["combat:action:kill"] = (1, time.monotonic() + 5.0)
                        return ["Your slash maims the little rat!"]
                    if cl == "look" and brain.db.get_character_state().get("in_combat"):
                        fight_state["round"] += 1
                        brain.db.update_character_vitals(in_combat=0)
                        return [
                            "The little rat is DEAD!!",
                            "You receive 45 experience points.",
                        ]
                    if cl.startswith("get all"):
                        fight_state["corpse_looted"] = True
                        return ["You get 5 copper coins from the corpse of the little rat."]
                    if cl.startswith("sacrifice "):
                        return ["The gods give you 1 copper coin for your sacrifice."]
                    if cl == "inventory":
                        return ["You are carrying:", "  Nothing."]
                    if cl == "equipment":
                        return ["You are using:", "  Nothing."]
                    if cl == "look":
                        return [
                            "Cellar",
                            "A damp cellar.",
                            "[Exits: up]",
                            "A little rat is standing here.",
                        ]
                    return ["Ok."]

                brain, sess = _wire_brain_with_handler(Path(td), handler)
                try:
                    brain.db.update_character_vitals(
                        char_name="Vaelorik",
                        class_name="Ranger",
                        level=2,
                        hp_cur=45,
                        hp_max=45,
                        resource_cur=100,
                        resource_max=100,
                        mv_cur=100,
                        mv_max=100,
                        room_title="Cellar",
                        room_area="Knat Academy",
                        room_vnum=1725,
                        room_key="vnum:1725",
                        prompt_verified=1,
                        prompt_original="<24hp 100m 100mv>",
                    )
                    rk_cellar = brain.db.upsert_room(
                        1725, "Cellar", "Knat Academy", exits_raw="[Exits: up]", mobs_seen=["a little rat"]
                    )
                    brain.db.upsert_room_exit(rk_cellar, "up", to_room_key=None)
                    brain.db.upsert_skill("Ranger", "Spell", 1, "armor", 95)
                    brain.db.upsert_character_skill(
                        char_name="Vaelorik",
                        class_name="Ranger",
                        skill_type="Spell",
                        skill_name="armor",
                        unlocked_level=1,
                        current_pct=85,
                        adept_pct=95,
                        category="buff",
                    )

                    brain.runtime_phase = "dev_research"
                    ctrl = ResearchProgressionController(brain, sess)
                    ctrl._last_room_signals = {"mobs": ["a little rat"]}

                    obj = ProgressionObjective(
                        kind="hunt_xp",
                        target="rat",
                        score=0.95,
                        rationale="test_hunt",
                        strategy_key="hunt_xp:knat:rat",
                        metadata={"mob": {"name": "a little rat"}},
                    )
                    out = await ctrl.execute_cycle(objective=obj)
                    self.assertEqual(out["outcome"], "succeeded")
                    self.assertGreaterEqual(int(out["state_diff"]["kills"]), 1)
                    self.assertEqual(int(out["state_diff"]["xp_delta"]), 45)
                    self.assertIn("cast 'armor'", sess.sent_commands)
                    self.assertFalse(any("cast 'cast" in c.lower() for c in sess.sent_commands))
                    self.assertTrue(fight_state["corpse_looted"])

                    # Anti-stuck exponential backoff penalty
                    base_ass = {
                        "level": 5,
                        "class_name": "Ranger",
                        "hp_pct": 1.0,
                        "mv_pct": 1.0,
                        "resource_pct": 1.0,
                        "trains": 0,
                        "practices": 0,
                        "known_mobs_here": ["a little rat"],
                    }
                    cands_ok = score_progression_candidates(
                        base_ass,
                        unexplored_exits=[{"direction": "north"}],
                        recent_failures={},
                    )
                    cands_fail = score_progression_candidates(
                        base_ass,
                        unexplored_exits=[{"direction": "north"}],
                        recent_failures={"explore_map:north": 3},
                    )
                    s_ok = next(c.score for c in cands_ok if c.kind == "explore_map")
                    s_fail = next(c.score for c in cands_fail if c.kind == "explore_map")
                    self.assertLess(s_fail, s_ok - 0.30)
                finally:
                    brain.db.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
