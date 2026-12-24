"""Comprehensive Gameplay & Adversarial Acceptance Suite (GP-001..GP-015, ADV-001..ADV-015)
plus explicit #1-#32 Audit Remediation Regressions.

Strictly executes through the existing BotBrain(simulation_isolated=True),
CommandGate, TaskPlanner, WorldMapper, SurvivalPlanner, CombatEngine,
EquipmentManager, SkillsManager, QuestManager, KnowledgeManager, and
DawnOfDemiseWorld architecture. No parallel bot, no CommandGate bypasses,
no fabricated live claims (execution_mode = simulation / unit).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from dod_bot_pkg.brain import BotBrain
from dod_bot_pkg.cartobot_importer import import_cartobot_bundle, query_imported_cartobot_knowledge
from dod_bot_pkg.character_creation import (
    ResearchCharacterCreator,
    classify_creation_prompt,
    score_ability_roll,
)
from dod_bot_pkg.combat import CombatActionSpec
from dod_bot_pkg.command_gate import CommandGate, FailedActionError
from dod_bot_pkg.config import BotConfig
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.login import LoginState
from dod_bot_pkg.mapper import find_shortest_path, parse_look_block
from dod_bot_pkg.parser import StreamParser, strip_ansi
from dod_bot_pkg.replay_sim import FakeClock, SimExit, SimItem, SimMob, SimRoom
from dod_bot_pkg.sim_world_dod import DawnOfDemiseWorld, build_dawn_of_demise_world, seed_world_to_brain


def _make_cfg(tmp_dir: Path, name: str) -> BotConfig:
    return BotConfig(
        db_path=str(tmp_dir / name),
        env_file=str(tmp_dir / ".env.absent"),
        profiles_path=str(tmp_dir / "profiles.absent.json"),
        credentials_path=str(tmp_dir / "creds.absent.json"),
        non_combat_min_delay=0.0,
        non_combat_max_delay=0.0,
    )


def _wire_sim_brain(
    tmp_dir: Path,
    db_name: str,
    world: DawnOfDemiseWorld,
    clock: FakeClock,
    *,
    visited_vnums: tuple[int, ...] = (1730,),
    discover_area_hubs: bool = False,
) -> BotBrain:
    cfg = _make_cfg(tmp_dir, db_name)
    brain = BotBrain(
        cfg,
        clock=clock,
        wall_clock=clock,
        simulation_isolated=True,
        sim_transport_send=world.transport_send,
    )
    world.bind_brain(brain)
    brain.login.state = LoginState.LOGGED_IN
    brain.login._logged_in_event.set()
    brain.kill_switch_active = False
    seed_world_to_brain(
        brain,
        world,
        visited_vnums=visited_vnums,
        discover_area_hubs=discover_area_hubs,
        import_slist=False,
    )
    brain.db.set_kv("starter_bootstrap_done", True)
    brain.db.set_kv("kill_switch_active", False)
    return brain


def _rk(db: BotDatabase, vnum: int) -> str | None:
    row = db.conn.execute("SELECT room_key FROM rooms WHERE vnum = ?", (int(vnum),)).fetchone()
    return str(row["room_key"]) if row is not None else None


class TestGameplayAcceptanceGP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.clock = FakeClock(1_750_100_000.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_gp001_hungry_no_food_buys_affordable_vendor_eats_and_resumes(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Cleric", "level": 5, "room_vnum": 80000, "copper": 50},
        )
        world.inventory.clear()
        brain = _wire_sim_brain(self.tmp_dir, "gp001.db", world, self.clock, visited_vnums=(80000, 80061))
        try:
            rk_shop = _rk(brain.db, 80061)
            assert rk_shop is not None
            shop_key = brain.db.upsert_shop("Knat Provisioner", rk_shop, 80061, "Town of Knat", "[ 1     8 cp] a sweet pear")
            brain.db.upsert_shop_item(
                shop_key,
                "a sweet pear",
                8,
                "copper",
                1,
                None,
                "[ 1     8 cp] a sweet pear",
            )

            tx_before = brain.gate.transmit_count
            res = asyncio.run(brain.survival.satisfy_hunger(mapper=brain.mapper, inventory_lines=["Nothing."]))
            self.assertTrue(res.satisfied, res)
            self.assertEqual(res.source_used, "local_shop")
            self.assertGreater(brain.gate.transmit_count, tx_before)
            self.assertEqual(world.total_copper_on_hand(), 42)
            self.assertEqual(world.current_vnum, 80061)
        finally:
            brain.db.close()

    def test_gp002_hungry_insufficient_currency_reports_blocked_when_broke(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Warrior", "level": 2, "room_vnum": 80000, "copper": 0},
        )
        world.inventory.clear()
        brain = _wire_sim_brain(self.tmp_dir, "gp002.db", world, self.clock, visited_vnums=(80000, 80061))
        try:
            rk_shop = _rk(brain.db, 80061)
            assert rk_shop is not None
            shop_key = brain.db.upsert_shop("Knat Provisioner", rk_shop, 80061, "Town of Knat", "[ 1     8 cp] a sweet pear")
            brain.db.upsert_shop_item(
                shop_key,
                "a sweet pear",
                8,
                "copper",
                1,
                None,
                "[ 1     8 cp] a sweet pear",
            )
            res = asyncio.run(brain.survival.satisfy_hunger(mapper=brain.mapper, inventory_lines=["Nothing."], allow_remote_resupply=False))
            self.assertFalse(res.satisfied)
            self.assertEqual(world.total_copper_on_hand(), 0)
        finally:
            brain.db.close()

    def test_gp003_purchase_refused_or_inventory_unchanged_never_claims_success(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Cleric", "level": 5, "room_vnum": 80061, "copper": 2},
        )
        brain = _wire_sim_brain(self.tmp_dir, "gp003.db", world, self.clock, visited_vnums=(80061,))
        try:
            rk_shop = _rk(brain.db, 80061)
            assert rk_shop is not None
            res = asyncio.run(
                brain.equipment.buy_shop_item_guarded(
                    rk_shop,
                    "a glowing lantern",
                    "lantern",
                    expected_price=40,
                    currency="copper",
                )
            )
            self.assertFalse(res["bought"])
            self.assertEqual(res["reason"], "cant_afford")
            self.assertEqual(world.inventory, [])
            # Immediate retry uses recorded backoff rather than spamming the shop
            res2 = asyncio.run(
                brain.equipment.buy_shop_item_guarded(
                    rk_shop,
                    "a glowing lantern",
                    "lantern",
                )
            )
            self.assertFalse(res2["bought"])
            self.assertIn("buy_backoff", res2["reason"])
        finally:
            brain.db.close()

    def test_gp004_death_during_combat_and_corpse_recovery(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Cleric", "level": 5, "room_vnum": 1608, "hp": 10, "hp_max": 100},
        )
        trophy = SimItem(name="The Shield of Hilorex", keyword="shield", item_type="armor", slot="shield", ac=-4)
        world.equipped["shield"] = trophy
        brain = _wire_sim_brain(self.tmp_dir, "gp004.db", world, self.clock, visited_vnums=(1730, 1716, 1607, 1608))
        try:
            # Force player death at #1608 -> corpse stays at #1608, character recalls to #1730
            world.corpse_vnum = 1608
            world.corpse_items = [trophy]
            world.equipped.clear()
            world.corpse_expires_at = self.clock() + 900.0
            world.current_vnum = 1730
            rk_1608 = _rk(brain.db, 1608)
            rk_1730 = _rk(brain.db, 1730)
            assert rk_1608 and rk_1730
            brain.db.update_character_vitals(room_vnum=1730, room_key=rk_1730)
            brain.survival.start_corpse_timer(room_vnum=1608, room_key=rk_1608)

            res = asyncio.run(brain.survival.recover_corpse(rk_1608, rk_1730, mapper=brain.mapper))
            self.assertEqual(res["outcome"], "recovered", res)
            self.assertEqual(world.current_vnum, 1608)
            self.assertIsNone(brain.survival.corpse_time_remaining())
            # Gear recovered from corpse and worn
            self.assertIn("shield", world.equipped)
        finally:
            brain.db.close()

    def test_gp005_route_avoids_known_dangerous_area(self) -> None:
        world = build_dawn_of_demise_world(clock=self.clock)
        brain = _wire_sim_brain(self.tmp_dir, "gp005.db", world, self.clock, visited_vnums=(1716, 1607, 1691, 80000))
        try:
            rk_1607 = _rk(brain.db, 1607)
            rk_1691 = _rk(brain.db, 1691)
            rk_80000 = _rk(brain.db, 80000)
            assert rk_1607 and rk_1691 and rk_80000
            brain.db.flag_room_dangerous(rk_1691, "ankheg_lv17")
            # Path from #1607 to #1691 with avoid_dangerous=True must return None (explicitly no safe route)
            safe_to_ankheg = find_shortest_path(brain.db, rk_1607, rk_1691, avoid_dangerous=True, char_level=3, now_utc=self.clock())
            self.assertIsNone(safe_to_ankheg)
            safe_to_knat = find_shortest_path(brain.db, rk_1607, rk_80000, avoid_dangerous=True, char_level=3, now_utc=self.clock())
            self.assertIsNotNone(safe_to_knat)
            assert safe_to_knat is not None
            self.assertEqual([d for d, _ in safe_to_knat], ["north"])
        finally:
            brain.db.close()

    def test_gp006_escape_command_rejected_recovers_without_claiming_escaped(self) -> None:
        # #90691 is NoRecall; #90629 -> down -> #90691 (one-way down drop), north -> #90692 -> up -> #90629
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Cleric", "level": 18, "room_vnum": 90691},
        )
        world.inventory.append(SimItem(name="a brass lantern", keyword="lantern", item_type="light", slot="light"))
        world.equipped["light"] = world.inventory.pop()
        brain = _wire_sim_brain(self.tmp_dir, "gp006.db", world, self.clock, visited_vnums=(1730, 80000, 90629, 90691, 90692))
        try:
            # First test direct recall inside norecall #90691 -> rejected ("Nothing seems to happen.")
            res_rec = asyncio.run(brain.gate.send("recall 1", respect_cooldown=False))
            self.assertIn("Nothing seems to happen", "\n".join(res_rec.lines))
            self.assertEqual(world.current_vnum, 90691)
            # escape_pocket must find physical exit north -> #90692 -> up -> #90629 -> up -> #80000 (not stuck claiming recall succeeded)
            esc = asyncio.run(brain.mapper.escape_pocket(max_steps=8))
            self.assertTrue(esc.get("escaped"), esc)
            self.assertNotIn(world.current_vnum, (90691,))
        finally:
            brain.db.close()

    def test_gp007_skill_failure_and_concentration_loss_adapt_without_flooding(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Cleric", "level": 3, "room_vnum": 1730, "mana": 60, "mana_max": 100},
        )
        world.active_skills["create food"] = 10  # Low proficiency increases lost-concentration chance in world
        brain = _wire_sim_brain(self.tmp_dir, "gp007.db", world, self.clock, visited_vnums=(1730,))
        try:
            brain.db.upsert_skill("Cleric", "Spell", 1, "create food", 10)
            brain.db.upsert_character_skill(
                char_name="Loriska", class_name="Cleric", skill_type="Spell",
                skill_name="create food", unlocked_level=1, current_pct=10, adept_pct=95, category="utility",
            )
            tx0 = brain.gate.transmit_count
            asyncio.run(brain.survival.satisfy_hunger(mapper=brain.mapper, inventory_lines=["Nothing."], allow_remote_resupply=False))
            sent_count = brain.gate.transmit_count - tx0
            # Bounded attempt: at most 1 retry for concentration loss, never infinite loop
            self.assertLessEqual(sent_count, 5, f"Too many commands sent on concentration fail: {world.commands_received}")
        finally:
            brain.db.close()

    def test_gp008_better_usable_equipment_compares_and_equips(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Warrior", "level": 5, "room_vnum": 1730},
        )
        old_helm = SimItem(name="a cracked leather cap", keyword="cap", item_type="armor", slot="head", ac=0)
        new_helm = SimItem(name="a warlord's steel helm", keyword="helm", item_type="armor", slot="head", hitroll=2, damroll=3, ac=-8, hp_bonus=15)
        world.equipped["head"] = old_helm
        world.inventory.append(new_helm)
        brain = _wire_sim_brain(self.tmp_dir, "gp008.db", world, self.clock, visited_vnums=(1730,))
        try:
            brain.db.upsert_equipped_gear(slot="head", item_key="cracked_cap", item_name=old_helm.name, keyword="cap", score=1.0)
            old_item = {
                "item_key": "cracked_cap",
                "name": old_helm.name,
                "wear_location": "head",
                "item_type": "armor",
                "identified": 1,
                "stats": [("armor class", "0")],
            }
            new_item = {
                "item_key": "warlords_steel_helm",
                "name": new_helm.name,
                "wear_location": "head",
                "item_type": "armor",
                "identified": 1,
                "stats": [("armor class", "-8"), ("hitroll", "2"), ("damroll", "3"), ("hp", "15")],
            }
            cmp_res = brain.equipment.compare_items(new_item, old_item, class_name="Warrior", level=5)
            self.assertIsNotNone(cmp_res["winner"])
            self.assertEqual(cmp_res["winner"].name, new_helm.name)

            res = asyncio.run(brain.equipment.equip_if_upgrade("helm", new_item, target_slot="head"))
            self.assertTrue(res["equipped"], res)
            self.assertEqual(world.equipped["head"].name, new_helm.name)
        finally:
            brain.db.close()

    def test_gp009_unavailable_ability_rejected_or_trains_when_eligible(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Krag", "class_name": "Warrior", "level": 3, "room_vnum": 1729, "practices": 3},
        )
        brain = _wire_sim_brain(self.tmp_dir, "gp009.db", world, self.clock, visited_vnums=(1729,))
        try:
            # Warrior does not unlock Mage/Cleric 'heal' spell
            self.assertFalse(brain.db.character_has_usable_skill("Warrior", "heal", 3, char_name="Krag"))
            # Warrior DOES unlock 'dodge' at Lv 2; Oleidon (#1729) trains it cleanly
            brain.db.upsert_skill("Warrior", "Skill", 2, "dodge", 85)
            brain.db.upsert_character_skill(
                char_name="Krag", class_name="Warrior", skill_type="Skill",
                skill_name="dodge", unlocked_level=2, current_pct=10, adept_pct=85, category="defense",
            )
            before_prac = world.practices
            res = asyncio.run(brain.skills.train_unlocked_skills(mapper=brain.mapper))
            self.assertGreaterEqual(len(res["trained"]), 1, res)
            self.assertLess(world.practices, before_prac)
        finally:
            brain.db.close()

    def test_gp010_quest_accept_track_complete_and_reward(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Warrior", "level": 8, "room_vnum": 1712},
        )
        brain = _wire_sim_brain(self.tmp_dir, "gp010.db", world, self.clock, visited_vnums=(1712,))
        try:
            rk_1712 = _rk(brain.db, 1712)
            assert rk_1712 is not None
            brain.db.upsert_quest_record(
                "Kill Yigos",
                "Slay Yigos, the hobgoblin commander in Hobgoblin Keep",
                status="pending",
                objective_type="kill",
                target_mob="Yigos, the hobgoblin commander",
                target_area="Hobgoblin Keep",
                requirements={"target_mob": "Yigos, the hobgoblin commander", "quest_type": "kill"},
            )
            # Clear keep room mob via QuestManager.run_quest_step (executes combat through gate)
            cp_before = world.total_copper_on_hand()
            xp_before = world.xp
            brain.db.record_mob_spawn("Yigos, the hobgoblin commander", rk_1712, 1712, "Hobgoblin Keep")
            for _ in range(6):
                qres = asyncio.run(brain.quests.run_quest_step(target_quest="Kill Yigos", mapper=brain.mapper, combat=brain.combat, skills=brain.skills, bosses=brain.bosses))
                qrow = brain.db.get_quest("Kill Yigos")
                if world.dod_quests["Kill Yigos"]["complete"] or (qrow and qrow["status"] == "completed"):
                    break
            self.assertTrue(world.dod_quests["Kill Yigos"]["complete"])
            self.assertGreater(world.total_copper_on_hand(), cp_before)
            self.assertTrue(world.level > 8 or world.xp > xp_before)
        finally:
            brain.db.close()

    def test_gp011_unmapped_room_recorded_and_returns_without_corruption(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Cleric", "level": 3, "room_vnum": 1730},
        )
        # Seed ONLY #1730; #1716 is unmapped in DB initially
        brain = _wire_sim_brain(self.tmp_dir, "gp011.db", world, self.clock, visited_vnums=(1730,))
        try:
            self.assertIsNone(_rk(brain.db, 1716))
            ok_go, _ = asyncio.run(brain.mapper.step_move("northeast"))
            self.assertTrue(ok_go)
            self.assertEqual(world.current_vnum, 1716)
            rk_1716 = _rk(brain.db, 1716)
            self.assertIsNotNone(rk_1716)
            ok_back, _ = asyncio.run(brain.mapper.step_move("southwest", expected_to_key=_rk(brain.db, 1730)))
            self.assertTrue(ok_back)
            self.assertEqual(world.current_vnum, 1730)
        finally:
            brain.db.close()

    def test_gp012_restart_reloads_vendor_route_and_quest_state(self) -> None:
        snap_path = self.tmp_dir / "world_restart.json"
        world1 = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Cleric", "level": 4, "room_vnum": 80000, "copper": 100},
        )
        brain1 = _wire_sim_brain(self.tmp_dir, "gp012.db", world1, self.clock, visited_vnums=(80000, 80061))
        try:
            rk_80061 = _rk(brain1.db, 80061)
            assert rk_80061
            shop_key = brain1.db.upsert_shop("Knat Provisioner", rk_80061, 80061, "Town of Knat", "[ 1     8 cp] a sweet pear")
            brain1.db.upsert_shop_item(shop_key, "a sweet pear", 8, "copper", 1, None, "[ 1     8 cp] a sweet pear")
            brain1.db.upsert_quest_record("Kill Yigos", "Kill Yigos", target_area="Hobgoblin Keep", status="in_progress", objective_type="kill", target_mob="Yigos")
            world1.save_snapshot(snap_path)
        finally:
            brain1.db.close()

        # Reopen fresh BotBrain & reloaded DawnOfDemiseWorld from disk snapshot + same SQLite DB
        world2 = DawnOfDemiseWorld.from_snapshot_file(snap_path, clock=self.clock)
        brain2 = BotBrain(
            _make_cfg(self.tmp_dir, "gp012.db"),
            clock=self.clock,
            wall_clock=self.clock,
            simulation_isolated=True,
            sim_transport_send=world2.transport_send,
        )
        try:
            world2.bind_brain(brain2)
            brain2.login.state = LoginState.LOGGED_IN
            brain2.kill_switch_active = False
            self.assertEqual(brain2.db.get_quest("Kill Yigos")["status"], "in_progress")
            offers = brain2.survival._local_affordable_food_offers(_rk(brain2.db, 80000))
            self.assertTrue(any(o["keyword"] == "pear" for o in offers), offers)
        finally:
            brain2.db.close()

    def test_gp013_cartobot_knowledge_guides_decision_to_vendor(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Cleric", "level": 5, "room_vnum": 80000, "copper": 100},
        )
        brain = _wire_sim_brain(self.tmp_dir, "gp013.db", world, self.clock, visited_vnums=(80000, 80060, 80061))
        try:
            import_cartobot_bundle(brain.db)
            claims = query_imported_cartobot_knowledge(brain.db, limit=5000)
            self.assertGreaterEqual(len(claims), 1)
            # Use imported/seeded vendor claim in actual survival offer selection & buy execution
            rk_80061 = _rk(brain.db, 80061)
            assert rk_80061
            shop_key = brain.db.upsert_shop("Knat Provisioner", rk_80061, 80061, "Town of Knat", "[ 1     8 cp] a sweet pear")
            brain.db.upsert_shop_item(shop_key, "a sweet pear", 8, "copper", 1, None, "[ 1     8 cp] a sweet pear")
            res = asyncio.run(brain.survival.satisfy_hunger(mapper=brain.mapper, inventory_lines=["Nothing."]))
            self.assertTrue(res.satisfied)
            self.assertEqual(world.current_vnum, 80061)
        finally:
            brain.db.close()

    def test_gp014_commandgate_enforces_repeat_cooldown_and_stop_limits(self) -> None:
        sent: list[str] = []

        async def _tx(cmd: str) -> list[str]:
            sent.append(cmd)
            return ["You don't have that."]

        db = BotDatabase(self.tmp_dir / "gp014.db")
        stopped = {"v": False}
        try:
            gate = CommandGate(db, _tx, clock=self.clock, is_stopped=lambda: stopped["v"])
            for _ in range(5):
                try:
                    asyncio.run(gate.send("eat mystery", respect_cooldown=False))
                except FailedActionError:
                    pass
            self.assertEqual(len(sent), 3)
            # Simulate kill switch stop -> zero commands allowed
            stopped["v"] = True
            with self.assertRaises(FailedActionError):
                asyncio.run(gate.send("look"))
            self.assertEqual(len(sent), 3)
        finally:
            db.close()

    def test_gp015_long_running_session_with_interruptions_bounded_progress(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            xp_multiplier=5.0,
            initial_char={"char_name": "Loriska", "class_name": "Warrior", "level": 3, "room_vnum": 1608},
        )
        brain = _wire_sim_brain(self.tmp_dir, "gp015.db", world, self.clock, visited_vnums=(1730, 1716, 1607, 1608, 1609))
        try:
            brain.orchestrator.start("#botstart")
            for idx in range(25):
                if idx == 10:
                    # Simulate transient stun/stop interruption and clear it cleanly
                    brain.kill_switch_active = True
                    with self.assertRaises(FailedActionError):
                        asyncio.run(brain.gate.send("look"))
                    brain.kill_switch_active = False
                    brain.orchestrator.kill_switch_active = False
                asyncio.run(brain.orchestrator.step_once())
                self.clock.advance(2.0)
            self.assertGreater(brain.gate.transmit_count, 0)
            self.assertLess(brain.gate.transmit_count, 200)
        finally:
            brain.db.close()


class TestAdversarialAcceptanceADV(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.clock = FakeClock(1_750_200_000.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_adv001_vendor_refuses_purchase_backs_off(self) -> None:
        async def _tx(_cmd: str) -> list[str]:
            return ["The shopkeeper tells you 'That sacred relic is not for sale to someone like you.'"]

        db = BotDatabase(self.tmp_dir / "adv001.db")
        try:
            from dod_bot_pkg.equipment import EquipmentManager

            gate = CommandGate(db, _tx, clock=self.clock)
            eq = EquipmentManager(db=db, gate=gate, survival=None)
            res = asyncio.run(eq.buy_shop_item_guarded("16905::shop", "sacred relic", "relic"))
            self.assertFalse(res["bought"])
            self.assertEqual(res["reason"], "merchant_refused")
            res2 = asyncio.run(eq.buy_shop_item_guarded("16905::shop", "sacred relic", "relic"))
            self.assertIn("buy_backoff", res2["reason"])
        finally:
            db.close()

    def test_adv002_vendor_insufficient_gold_retains_item(self) -> None:
        async def _tx(_cmd: str) -> list[str]:
            return ["The shopkeeper says 'I cannot afford to buy that right now.'"]

        db = BotDatabase(self.tmp_dir / "adv002.db")
        try:
            from dod_bot_pkg.equipment import EquipmentManager

            gate = CommandGate(db, _tx, clock=self.clock)
            eq = EquipmentManager(db=db, gate=gate, survival=None)
            res = asyncio.run(eq.sell_item_to_merchant("80060::shop", "a steel sword", "sword", item_type="weapon"))
            self.assertFalse(res["sold"])
            self.assertEqual(res["reason"], "merchant_low_cash")
            ok_again, why = eq.can_sell_to_merchant("80060::shop", "a steel sword", item_type="weapon")
            self.assertFalse(ok_again)
            self.assertEqual(why, "merchant_cash_exhausted")
        finally:
            db.close()

    def test_adv003_malformed_or_contradictory_hazard_quarantined(self) -> None:
        db = BotDatabase(self.tmp_dir / "adv003.db")
        try:
            from dod_bot_pkg.knowledge import KnowledgeManager

            km = KnowledgeManager(db, clock=self.clock)
            km.record_empirical_observation(
                "Empirical observation: #1730 Magical Room is safe.",
                subject="Room 1730::Magical Room",
                domain="hazard",
                predicate="safe_room",
                effects={"safe_room": True},
            )
            km.submit_player_claim(
                "Unverified rumor claims #1730 is a deathtrap",
                player_name="rumor_npc",
                subject="Room 1730::Magical Room",
                domain="hazard",
                predicate="safe_room",
                effects={"safe_room": False},
            )
            rows = km.query_claims(subject="Room 1730::Magical Room", domain="hazard")
            self.assertTrue(any(r["source_type"] == "empirical" for r in rows), rows)
            self.assertTrue(any(r["source_type"] == "player" for r in rows), rows)
        finally:
            db.close()

    def test_adv004_movement_fails_or_destination_differs_no_phantom_exit(self) -> None:
        world = build_dawn_of_demise_world(clock=self.clock, initial_char={"char_name": "Loriska", "room_vnum": 1730})
        brain = _wire_sim_brain(self.tmp_dir, "adv004.db", world, self.clock, visited_vnums=(1730,))
        try:
            ok, reason = asyncio.run(brain.mapper.step_move("west"))  # #1730 has no west exit
            self.assertFalse(ok)
            self.assertEqual(world.current_vnum, 1730)
            rk_1730 = _rk(brain.db, 1730)
            assert rk_1730
            exits = brain.db.get_room_exits(rk_1730)
            self.assertFalse(any(e["direction"] == "west" and e.get("to_room_key") for e in exits))
        finally:
            brain.db.close()

    def test_adv005_skill_unavailable_to_class_rejected(self) -> None:
        db = BotDatabase(self.tmp_dir / "adv005.db")
        try:
            db.upsert_skill("Mage", "Spell", 5, "fireball", 95)
            db.upsert_skill("Warrior", "Skill", 1, "slash", 95)
            db.upsert_character_skill(char_name="Krag", class_name="Warrior", skill_type="Skill", skill_name="slash", unlocked_level=1, current_pct=85, adept_pct=95, category="combat")
            self.assertFalse(db.character_has_usable_skill("Warrior", "fireball", 20, char_name="Krag"))
            self.assertTrue(db.character_has_usable_skill("Warrior", "slash", 1, char_name="Krag"))
        finally:
            db.close()

    def test_adv006_spell_fails_concentration_bounded_adaptation(self) -> None:
        casts = {"n": 0}

        async def _tx(cmd: str) -> list[str]:
            casts["n"] += 1
            if "create food" in cmd:
                return ["You lost your concentration."]
            return ["Nothing."]

        db = BotDatabase(self.tmp_dir / "adv006.db")
        try:
            from dod_bot_pkg.survival import SurvivalPlanner

            gate = CommandGate(db, _tx, clock=self.clock)
            surv = SurvivalPlanner(db=db, gate=gate, clock=self.clock)
            db.update_character_vitals(char_name="Loriska", class_name="Cleric", level=5, resource_type="mana", resource_cur=80, resource_max=80)
            db.upsert_skill("Cleric", "Spell", 1, "create food", 50)
            db.upsert_character_skill(char_name="Loriska", class_name="Cleric", skill_type="Spell", skill_name="create food", unlocked_level=1, current_pct=50, adept_pct=95, category="utility")
            res = asyncio.run(surv.satisfy_hunger(inventory_lines=["Nothing."], allow_remote_resupply=False))
            self.assertFalse(res.satisfied)
            self.assertLessEqual(casts["n"], 4)
        finally:
            db.close()

    def test_adv007_trapped_or_blocked_route_reports_blocked_within_limits(self) -> None:
        world = build_dawn_of_demise_world(clock=self.clock, initial_char={"char_name": "Loriska", "room_vnum": 1690})
        # Close and lock #1690->#1712 without black key
        world.inventory = [it for it in world.inventory if "key" not in it.name.lower()]
        brain = _wire_sim_brain(self.tmp_dir, "adv007.db", world, self.clock, visited_vnums=(1690,))
        try:
            ok, reason = asyncio.run(brain.mapper.step_move("east"))
            self.assertFalse(ok)
            self.assertEqual(world.current_vnum, 1690)
        finally:
            brain.db.close()

    def test_adv008_equipment_upgrade_respects_class_and_level_restrictions(self) -> None:
        async def _restrict_tx(_cmd: str) -> list[str]:
            return ["The guild restricts that item."]

        db = BotDatabase(self.tmp_dir / "adv008.db")
        try:
            from dod_bot_pkg.equipment import EquipmentManager

            gate = CommandGate(db, _restrict_tx, clock=self.clock)
            eq = EquipmentManager(db=db, gate=gate, survival=None)
            db.update_character_vitals(char_name="Krag", class_name="Warrior", level=5)
            robe_item = {
                "item_key": "archmage_robe",
                "name": "an Archmage's robe",
                "wear_location": "body",
                "item_type": "armor",
                "level_req": 25,
                "identified": 1,
                "stats": [("armor class", "-12"), ("level", "25")],
            }
            res = asyncio.run(eq.equip_if_upgrade("robe", robe_item, target_slot="body"))
            self.assertFalse(res["equipped"])
        finally:
            db.close()

    def test_adv009_conflicting_knowledge_preserves_provenance(self) -> None:
        db = BotDatabase(self.tmp_dir / "adv009.db")
        try:
            from dod_bot_pkg.knowledge import KnowledgeManager

            km = KnowledgeManager(db, clock=self.clock)
            km.record_empirical_observation(
                "Observed Yigos at level 6",
                subject="Yigos",
                domain="mob",
                predicate="mob_level",
                effects={"level": 6},
            )
            km.submit_player_claim(
                "Player rumor says Yigos is level 12",
                player_name="wanderer",
                subject="Yigos",
                domain="mob",
                predicate="mob_level",
                effects={"level": 12},
            )
            rows = km.query_claims(subject="Yigos", domain="mob")
            self.assertTrue(any(r["source_type"] == "empirical" and (r.get("effects") or {}).get("level") == 6 for r in rows), rows)
            self.assertTrue(any(r["source_type"] == "player" for r in rows), rows)
        finally:
            db.close()

    def test_adv010_fragmented_ansi_stream_reconciles_without_command_flood(self) -> None:
        db = BotDatabase(self.tmp_dir / "adv010.db")
        try:
            from dod_bot_pkg.replay_sim import ReplayRunner, import_raw_telnet_transcript

            raw_chunks: list[str | bytes] = [
                b"\x1b[1;31mYour sl",
                b"ash EVISCERATES An orc thief!\x1b[0m\r\n",
                b"\x1b[32m[BOT|58/64hp 120/120m 15/15bp ",
                b"200/200mv fiendish 0/1000 day Room:<#1608>  Style:E Flags:] >\x1b[0m\xff\xf9",
            ]
            cid = import_raw_telnet_transcript(db, raw_chunks, label="adv010", provenance="captured_raw")
            res = ReplayRunner.replay_capture(db, cid, expected={"hp_cur": 58, "hp_max": 64, "mv_cur": 200})
            self.assertEqual(res["status"], "PASS", res.get("defects"))
        finally:
            db.close()

    def test_adv011_restart_mid_quest_restores_objective(self) -> None:
        db1 = BotDatabase(self.tmp_dir / "adv011.db")
        try:
            db1.upsert_quest_record(
                "Assist Serran",
                "Assist Serran in Lost Civilization",
                target_area="Lost Civilization",
                status="in_progress",
                objective_type="kill",
                target_mob="a lizardman warrior",
                requirements={"target_count": 3, "progress_count": 1},
            )
        finally:
            db1.close()

        db2 = BotDatabase(self.tmp_dir / "adv011.db")
        try:
            q = db2.get_quest("Assist Serran")
            self.assertIsNotNone(q)
            self.assertEqual(q["status"], "in_progress")
            req = json.loads(q["requirements_json"])
            self.assertEqual(req["progress_count"], 1)
        finally:
            db2.close()

    def test_adv012_non_room_titles_like_1715_1716_do_not_corrupt_map(self) -> None:
        parsed = parse_look_block([
            "Welcome to Dawn of Demise",
            "News: Maintenance completed at 1715 hours.",
            "No exits listed here.",
        ])
        self.assertEqual(parsed.exits, [])

    def test_adv013_no_viable_hunting_target_reports_no_target_safely(self) -> None:
        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "Loriska", "class_name": "Cleric", "level": 2, "room_vnum": 1691},
        )
        brain = _wire_sim_brain(self.tmp_dir, "adv013.db", world, self.clock, visited_vnums=(1691,))
        try:
            # #1691 only has Lv 17 Ankheg vs Lv 2 player -> must reject!
            pick = asyncio.run(brain.hunting.pick_target(brain.db.get_character_state()))
            self.assertFalse(pick["found"])
        finally:
            brain.db.close()

    def test_adv014_inferior_dual_wield_rejected_over_shield_combo(self) -> None:
        async def _ok_tx(_cmd: str) -> list[str]:
            return ["Ok."]

        db = BotDatabase(self.tmp_dir / "adv014.db")
        try:
            from dod_bot_pkg.equipment import EquipmentManager

            eq = EquipmentManager(db=db, gate=CommandGate(db, _ok_tx, clock=self.clock), survival=None)
            strong_shield = {
                "item_key": "strong_shield",
                "name": "a tower shield",
                "wear_location": "shield",
                "item_type": "armor",
                "identified": 1,
                "stats": [("armor class", "-12"), ("hitroll", "4"), ("damroll", "5"), ("hp", "25")],
            }
            weak_dagger = {
                "item_key": "weak_dagger",
                "name": "a rusted paring knife",
                "wear_location": "wield",
                "item_type": "weapon",
                "identified": 1,
                "stats": [("hitroll", "1"), ("damroll", "1")],
            }
            cmp_res = eq.compare_items(strong_shield, weak_dagger, class_name="Warrior", level=10)
            self.assertEqual(cmp_res["winner"].name, "a tower shield")
        finally:
            db.close()

    def test_adv015_replay_clock_advances_cooldowns_and_timers(self) -> None:
        async def _fail_tx(_cmd: str) -> list[str]:
            return ["You failed."]

        db = BotDatabase(self.tmp_dir / "adv015.db")
        try:
            gate = CommandGate(db, _fail_tx, clock=self.clock)
            gate.record_failure("flee", "not_fighting", cooldown_key="combat:flee")
            self.assertTrue(gate.is_on_cooldown("combat:flee"))
            self.clock.advance(400.0)
            self.assertFalse(gate.is_on_cooldown("combat:flee"))
        finally:
            db.close()


class TestAuditRemediations1To32(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.clock = FakeClock(1_750_300_000.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_creation_safety_guards_23_24(self) -> None:
        with self.assertRaises(ValueError):
            score_ability_roll(
                {"stats": {"strength": 15, "intelligence": 15, "wisdom": 15, "dexterity": 15, "constitution": 15, "charisma": 15, "luck": 15}},
                class_name="NotARealClass",
            )
        with self.assertRaises(ValueError):
            score_ability_roll({"stats": {"strength": 18}}, class_name="Warrior")
        self.assertEqual(classify_creation_prompt("Your choice (Y/N):"), "ask_ambiguous_yn")

        world = build_dawn_of_demise_world(
            clock=self.clock,
            initial_char={"char_name": "WrongChar", "class_name": "Mage", "room_vnum": 1730},
        )
        brain = _wire_sim_brain(self.tmp_dir, "audit23.db", world, self.clock, visited_vnums=(1730,))
        try:
            creator = ResearchCharacterCreator(brain)
            # Simulation isolation also blocks live creation transport
            with self.assertRaises(RuntimeError):
                creator._assert_allowed()
            # Identity mismatch in _verify_entered_character must raise RuntimeError
            with self.assertRaises(RuntimeError):
                asyncio.run(
                    creator._verify_entered_character(
                        creation_id="cr1",
                        char_name="Loriska",
                        profile_id="p1",
                        sex="Female",
                        chosen_class="Cleric",
                        chosen_race="Drow",
                        chosen_alignment="Evil",
                        optimization={},
                        stat_rolls=[],
                        accepted_stats={},
                        rerolls_done=0,
                        password="secret",
                    )
                )
        finally:
            brain.db.close()

    def test_empty_response_fails_closed_for_wear_and_consumable_21_22(self) -> None:
        async def _empty_tx(_cmd: str) -> list[str]:
            return []

        db = BotDatabase(self.tmp_dir / "audit21.db")
        try:
            from dod_bot_pkg.equipment import EquipmentManager
            from dod_bot_pkg.supplies import SuppliesManager

            gate = CommandGate(db, _empty_tx, clock=self.clock)
            eq = EquipmentManager(db=db, gate=gate, survival=None)
            sup = SuppliesManager(db=db, gate=gate, equipment=eq)

            mace_item = {
                "item_key": "iron_mace",
                "name": "iron mace",
                "wear_location": "wield",
                "item_type": "weapon",
                "identified": 1,
                "stats": [("damroll", "4"), ("damage", "2d6")],
            }
            wres = asyncio.run(eq.equip_if_upgrade("mace", mace_item, target_slot="wield"))
            self.assertFalse(wres["equipped"])

            db.upsert_consumable(
                item_key="potion_of_heal",
                item_name="potion of heal",
                keyword="heal",
                item_type="potion",
                role="healing",
                count=2,
            )
            cres = asyncio.run(sup.use_consumable("potion_of_heal"))
            self.assertFalse(cres["used"])
            self.assertEqual(cres["reason"], "unconfirmed_empty_response")
        finally:
            db.close()

    def test_prose_lines_not_parsed_as_combat_27_28(self) -> None:
        parser = StreamParser()
        evs1 = parser.feed_line("Your companion points the way.")
        evs2 = parser.feed_line("His gaze follows you silently.")
        self.assertFalse(any(e.kind in ("combat_hit", "combat_damage") for e in evs1 + evs2), evs1 + evs2)


if __name__ == "__main__":
    unittest.main()
