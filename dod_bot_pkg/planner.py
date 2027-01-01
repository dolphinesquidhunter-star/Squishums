"""Task Planner for Dawn of Demise Orchestrator (Python 3.10+ stdlib only).

Determines the single highest-priority next action strictly in order:
1. Survival & recovery (corpse timer, bp/resource refill, hunger, thirst)
2. Low-level starter gear bootstrap (mapped chest and smithy)
3. Training (unlocked untrained skills when trainer/practice points available)
4. Equipment (carry/weight relief, unidentified items, upgrade evaluation)
5. Hunting & travel (active combat, variety cycle, hunting/exploration)
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from dod_bot_pkg.combat import CombatEngine
from dod_bot_pkg.config import QUEST_PRIORITY_MIN_LEVEL
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.equipment import EquipmentManager
from dod_bot_pkg.skills import SkillsManager
from dod_bot_pkg.survival import SurvivalPlanner
from dod_bot_pkg.mapper import find_shortest_path


@dataclass
class PlannedTask:
    task_type: str  # 'corpse_recovery' | 'bp_refill' | 'hunger' | 'thirst' | 'training' | 'equipment' | 'quest' | 'hunting' | 'travel' | 'idle'
    category: str   # 'survival' | 'training' | 'equipment' | 'quest' | 'hunting'
    reason: str
    target: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)


class TaskPlanner:
    """Priority-ordered autonomous task planner."""

    def __init__(
        self,
        db: BotDatabase,
        survival: SurvivalPlanner,
        combat: CombatEngine,
        skills: SkillsManager,
        equipment: EquipmentManager,
        quests: Optional[Any] = None,
        learning: Optional[Any] = None,
        mapper: Optional[Any] = None,
        bosses: Optional[Any] = None,
        blood: Optional[Any] = None,
        supplies: Optional[Any] = None,
        catalogue: Optional[Any] = None,
        ladder: Optional[Any] = None,
        knat_survey: Optional[Any] = None,
        hunting: Optional[Any] = None,
        supervisor: Optional[Any] = None,
        area_readiness: Optional[Any] = None,
        mastery: Optional[Any] = None,
        bootstrap: Optional[Any] = None,
        knowledge: Optional[Any] = None,
        world_intel: Optional[Any] = None,
        enforce_catalogue_phase: bool = False,
        quest_priority_min_level: int = QUEST_PRIORITY_MIN_LEVEL,
    ) -> None:
        self.db = db
        self.survival = survival
        self.combat = combat
        self.skills = skills
        self.equipment = equipment
        self.quests = quests
        self.learning = learning
        self.mapper = mapper
        self.bosses = bosses
        self.blood = blood
        self.supplies = supplies
        self.catalogue = catalogue
        self.ladder = ladder
        self.knat_survey = knat_survey
        self.hunting = hunting
        self.supervisor = supervisor
        self.area_readiness = area_readiness
        self.mastery = mastery
        self.bootstrap = bootstrap
        self.knowledge = knowledge
        self.world_intel = world_intel
        self.enforce_catalogue_phase = bool(enforce_catalogue_phase)
        self.quest_priority_min_level = int(quest_priority_min_level)

    def _query_unified(
        self,
        subject: str,
        *,
        domain: Optional[str] = None,
        entity_type: Optional[str] = None,
        category: Optional[str] = None,
        player_state: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Retrieve combined KnowledgeManager + WorldIntelligence guidance safely."""
        clean_subj = str(subject or "").strip()
        if not clean_subj:
            return {}
        ps = player_state or {}
        cls_name = ps.get("class_name")
        lvl = ps.get("level")
        if self.knowledge is not None and hasattr(self.knowledge, "query_unified_guidance"):
            try:
                return dict(
                    self.knowledge.query_unified_guidance(
                        clean_subj,
                        domain=domain,
                        entity_type=entity_type,
                        category=category,
                        class_name=str(cls_name) if cls_name else None,
                        level=int(lvl) if lvl is not None else None,
                        world_intel=self.world_intel,
                    )
                )
            except Exception:
                pass
        if self.world_intel is not None and hasattr(self.world_intel, "query_unified_knowledge"):
            try:
                return dict(
                    self.world_intel.query_unified_knowledge(
                        clean_subj,
                        entity_type=entity_type,
                        category=category,
                        class_name=str(cls_name) if cls_name else None,
                        level=int(lvl) if lvl is not None else None,
                        knowledge=self.knowledge,
                    )
                )
            except Exception:
                pass
        return {}

    def _build_decision_knowledge_context(
        self,
        player_state: dict[str, Any],
        *,
        guided: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Gather compact relevant help mechanics, hazards, and uncertainty flags for this decision cycle."""
        cur_area = str(player_state.get("room_area") or player_state.get("area") or "").strip()
        hunt_target = str(self.db.get_kv("active_hunt_target") or "").strip()
        cls_name = str(player_state.get("class_name") or "").strip()

        area_g = self._query_unified(cur_area, entity_type="area", category="area", player_state=player_state) if cur_area else {}
        hunt_g = self._query_unified(hunt_target, domain="combat_encounter", entity_type="mob", category="mob", player_state=player_state) if hunt_target else {}
        cls_g = self._query_unified(cls_name, domain="mechanic", entity_type="class", player_state=player_state) if cls_name else {}

        uncertainties: list[str] = []
        hazards: list[str] = []
        for label, g in (("area", area_g), ("hunt_target", hunt_g), ("class", cls_g)):
            if not g:
                continue
            for uf in g.get("uncertainty_flags") or []:
                tag = f"{label}:{uf}"
                if tag not in uncertainties:
                    uncertainties.append(tag)
            if g.get("avoid_mob"):
                hazards.append(f"avoid_mob:{g.get('subject') or hunt_target}")
            for imm in g.get("immune_actions") or []:
                hazards.append(f"{label}:immune_to:{imm}")

        rk = player_state.get("room_key")
        room_flags_low = ""
        if rk and hasattr(self.db, "get_room"):
            try:
                rm = self.db.get_room(str(rk))
                if rm:
                    room_flags_low = str(rm.get("flags") or "").lower()
            except Exception:
                room_flags_low = ""
        if any(tok in room_flags_low for tok in ("water", "swim", "underwater", "wet")):
            hazards.append("room:wet_or_water")
        if any(tok in room_flags_low for tok in ("shut", "locked", "no_recall")):
            hazards.append("room:restricted_exit_or_recall")

        repo_available = False
        repo_context: dict[str, list[dict[str, Any]]] = {}
        repo_room_telemetry: Optional[dict[str, Any]] = None
        repo_mob_prior: Optional[dict[str, Any]] = None
        try:
            from dod_bot_pkg.knowledge_access import KnowledgeRepository

            repo = KnowledgeRepository(self.db)
            repo_available = bool(repo.available)
            vnum_val = player_state.get("room_vnum")
            if vnum_val is None and rk:
                head = str(rk).split("::", 1)[0].strip()
                if head.isdigit():
                    vnum_val = int(head)
            if vnum_val is not None:
                telem = repo.get_room_telemetry(vnums={int(vnum_val)})
                repo_room_telemetry = telem.get(int(vnum_val))
                if repo_room_telemetry and repo_room_telemetry.get("archive_death_room"):
                    if "room:cartobot_historical_death_room" not in hazards:
                        hazards.append("room:cartobot_historical_death_room")
            if hunt_target:
                repo_mob_prior = repo.get_mob_prior(hunt_target)
            raw_lvl = player_state.get("level")
            repo_context = repo.decision_context(
                area=cur_area or None,
                target_mob=hunt_target or None,
                class_name=cls_name or None,
                race=str(player_state.get("race") or "").strip() or None,
                level=int(raw_lvl) if raw_lvl is not None else None,
            )
        except Exception:
            repo_available = False

        return {
            "current_area": cur_area or None,
            "area_provenance": area_g.get("provenance_tier") if area_g else None,
            "active_hunt_target": hunt_target or None,
            "hunt_provenance": hunt_g.get("provenance_tier") if hunt_g else None,
            "hunt_avoid": bool(hunt_g.get("avoid_mob")) if hunt_g else False,
            "class_provenance": cls_g.get("provenance_tier") if cls_g else None,
            "uncertainty_flags": uncertainties,
            "hazards": hazards,
            "guided_area_count": len((guided or {}).get("areas") or []),
            "guided_ability_count": len((guided or {}).get("abilities") or []),
            "guided_quest_count": len((guided or {}).get("quests") or []),
            "repository_available": repo_available,
            "repository_room_telemetry": repo_room_telemetry,
            "repository_mob_prior": repo_mob_prior,
            "repository_context": repo_context,
        }

    def get_knowledge_guided_priorities(self, player_state: dict[str, Any]) -> dict[str, Any]:
        """Return ranked area, ability, equipment, quest, mob, and exploration priorities
        from unified KnowledgeManager + WorldIntelligenceEngine (live-verified strictly ahead of documented)."""
        if self.world_intel is None:
            empty = {
                "areas": [],
                "abilities": [],
                "equipment": [],
                "quests": [],
                "mobs": [],
                "exploration_targets": [],
            }
            empty["knowledge_context"] = self._build_decision_knowledge_context(player_state, guided=empty)
            return empty
        raw_classes = player_state.get("classes") or player_state.get("class_name") or ""
        cur_area = player_state.get("area") or player_state.get("current_area") or player_state.get("room_area")
        res = dict(
            self.world_intel.recommend_for_character(
                level=int(player_state.get("level") or 1),
                classes=raw_classes,
                known_skills=player_state.get("known_skills") or (),
                equipped_items=player_state.get("equipped_items") or (),
                hp_max=player_state.get("hp_max"),
                survivability_score=player_state.get("survivability_score"),
                current_area=cur_area,
            )
        )
        # Enrich top recommendations with unified uncertainty/provenance/hazard metadata
        for bucket, etype, key_field in (
            ("areas", "area", "area_name"),
            ("abilities", "spell", "name"),
            ("quests", "quest", "name"),
            ("mobs", "mob", "mob_name"),
        ):
            for entry in (res.get(bucket) or [])[:5]:
                subj = entry.get(key_field) or entry.get("name")
                if not subj:
                    continue
                ug = self._query_unified(str(subj), entity_type=etype, player_state=player_state)
                if ug:
                    entry["unified_provenance_tier"] = ug.get("provenance_tier")
                    entry["uncertainty_flags"] = list(ug.get("uncertainty_flags") or [])
                    if ug.get("avoid_mob"):
                        entry["avoid_mob"] = True
        res["knowledge_context"] = self._build_decision_knowledge_context(player_state, guided=res)
        return res

    def assess_character_progression(
        self, player_state: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Evaluate complete autonomous progression state across vitals, stats, skills, gear, quests, supplies, and area."""
        st = dict(player_state or self.db.get_character_state())
        needs = self.assess_needs(st)
        skill_prog = (
            self.skills.assess_skill_progression(st)
            if self.skills is not None and hasattr(self.skills, "assess_skill_progression")
            else {"practice_points": int(st.get("practice_points") or 0), "train_points": int(st.get("train_points") or 0)}
        )

        # Stats snapshot (reads real character_state columns with stat_* fallback)
        stats = {
            "str": st.get("strength") if st.get("strength") is not None else st.get("stat_str"),
            "int": st.get("intelligence") if st.get("intelligence") is not None else st.get("stat_int"),
            "wis": st.get("wisdom") if st.get("wisdom") is not None else st.get("stat_wis"),
            "dex": st.get("dexterity") if st.get("dexterity") is not None else st.get("stat_dex"),
            "con": st.get("constitution") if st.get("constitution") is not None else st.get("stat_con"),
            "cha": st.get("charisma") if st.get("charisma") is not None else st.get("stat_cha"),
            "lck": st.get("luck") if st.get("luck") is not None else st.get("stat_lck"),
        }

        # Active & eligible quests
        active_quests: list[Any] = []
        eligible_quest: Optional[dict[str, Any]] = None
        if self.quests is not None:
            try:
                active_quests = list(self.db.get_active_quests()) if hasattr(self.db, "get_active_quests") else []
            except Exception:
                active_quests = []
            try:
                eligible_quest = self.quests.get_next_eligible_quest(st)
            except Exception:
                eligible_quest = None

        # Current area suitability & ladder recommendation
        cur_area = st.get("room_area")
        area_report = None
        if cur_area and self.area_readiness is not None:
            try:
                area_report = self.area_readiness.evaluate_area_for_mapping(str(cur_area))
            except Exception:
                area_report = None

        ladder_rec = None
        if self.ladder is not None:
            try:
                ladder_rec = self.ladder.evaluate_area_progression(
                    st, learning=self.learning, area_readiness=self.area_readiness
                )
            except Exception:
                ladder_rec = None

        xp_zones = []
        if self.learning is not None and hasattr(self.learning, "rank_zones_by_xp_per_minute"):
            try:
                xp_zones = self.learning.rank_zones_by_xp_per_minute(player_level=st.get("level"))[:5]
            except Exception:
                xp_zones = []

        return {
            "identity": {
                "char_name": st.get("char_name"),
                "level": int(st.get("level") or 1),
                "class_name": st.get("class_name"),
                "race": st.get("race"),
                "alignment": st.get("alignment"),
                "xp_cur": st.get("xp_cur"),
                "xp_tnl": st.get("xp_tnl"),
            },
            "stats": stats,
            "vitals": {
                "hp_cur": st.get("hp_cur"),
                "hp_max": st.get("hp_max"),
                "resource_type": st.get("resource_type"),
                "resource_cur": st.get("resource_cur"),
                "resource_max": st.get("resource_max"),
                "mv_cur": st.get("mv_cur"),
                "mv_max": st.get("mv_max"),
                "gold": st.get("gold"),
                "total_copper": st.get("total_copper"),
            },
            "location": {
                "room_key": st.get("room_key"),
                "room_vnum": st.get("room_vnum"),
                "room_title": st.get("room_title"),
                "room_area": cur_area,
                "area_ready": bool(area_report.ready) if area_report is not None else None,
                "area_reasons": list(area_report.reasons) if area_report is not None else [],
            },
            "skills": skill_prog,
            "equipment": {
                "has_weapon": needs.get("has_weapon"),
                "armor_count": needs.get("armor_count"),
                "gear_satisfied": needs.get("gear_satisfied"),
                "gear_action": needs.get("gear_action"),
                "gear_candidate": needs.get("gear_candidate"),
            },
            "supplies": needs.get("survival_basics", {}),
            "quests": {
                "active_count": len(active_quests),
                "next_eligible_quest": eligible_quest,
            },
            "area_selection": {
                "ladder_recommendation": ladder_rec,
                "xp_zones_top": xp_zones,
            },
            "needs": needs,
        }

    def assess_needs(self, player_state: dict[str, Any]) -> dict[str, Any]:
        """Evaluate weapon/armor coverage, survival basics, and reachable gear sources from live SQLite."""
        lacks: list[str] = []
        satisfied: list[str] = []

        if hasattr(self.equipment, "assess_gear_coverage"):
            gear_cov = self.equipment.assess_gear_coverage(player_state)
        else:
            gear = self.db.get_equipped_gear()
            slots = {str(g.get("slot") or "").lower() for g in gear}
            has_w = bool(slots & {"wield", "wielded", "main_hand", "weapon", "dual_wield"})
            armor_c = sum(1 for g in gear if str(g.get("slot") or "").lower() not in {"wield", "wielded", "main_hand", "weapon", "dual_wield", "light"})
            gear_cov = {
                "has_weapon": has_w,
                "armor_count": armor_c,
                "baseline_armor": armor_c >= 2,
                "gear_satisfied": has_w and armor_c >= 2,
                "equipped_count": len(gear),
                "slots": sorted(slots),
            }

        has_weapon = bool(gear_cov.get("has_weapon"))
        armor_count = int(gear_cov.get("armor_count") or 0)
        gear_satisfied = bool(gear_cov.get("gear_satisfied"))

        if not has_weapon:
            lacks.append("missing_weapon")
        else:
            satisfied.append("weapon")
        if armor_count < 2:
            lacks.append("low_armor")
        else:
            satisfied.append("armor")

        # Survival basics: heals, food, water, recall + HP/BP vitals
        try:
            all_cons = self.db.get_all_consumables(include_empty=False)
        except Exception:
            all_cons = []
        heal_charges = 0
        food_count = 0
        water_count = 0
        recall_scroll_count = 0
        for c in all_cons:
            role = str(c.get("role") or "").lower()
            cname = str(c.get("item_name") or "").lower()
            charges = max(1, int(c.get("charges") or 1))
            if role == "healing":
                heal_charges += charges
            elif role == "food" or any(k in cname for k in ("bread", "ration", "steak", "meat", "food", "herring", "mushroom")):
                food_count += charges
            elif role in ("water", "drink") or any(k in cname for k in ("waterskin", "canteen", "water", "flask")):
                water_count += charges
            elif "recall" in role or "recall" in cname:
                recall_scroll_count += charges

        spell_heal_casts = 0
        if self.area_readiness is not None and hasattr(self.area_readiness, "_available_heal_spell_casts"):
            try:
                spell_heal_casts, _ = self.area_readiness._available_heal_spell_casts(player_state)
            except Exception:
                spell_heal_casts = 0
        else:
            cls_h = player_state.get("class_name")
            lvl_h = int(player_state.get("level") or 1)
            res_cur_h = player_state.get("resource_cur")
            res_type_h = str(player_state.get("resource_type") or "mana").lower()
            if cls_h and res_type_h != "bp":
                for sp_nm, sp_cost in (("cure light", 10), ("cure serious", 15), ("cure critical", 20), ("heal", 50)):
                    if self.db.character_has_usable_skill(cls_h, sp_nm, lvl_h, char_name=player_state.get("char_name")):
                        casts = 2 if res_cur_h is None else max(0, int(res_cur_h) // sp_cost)
                        spell_heal_casts = max(spell_heal_casts, casts)

        effective_heals = heal_charges + spell_heal_casts
        if effective_heals < 3:
            lacks.append("low_heals")
        else:
            satisfied.append("heals")

        recall_choice = self.db.get_kv("recall_choice")
        recall_available = bool(recall_choice or self.db.get_kv("recall_room_key") or recall_scroll_count > 0)

        restock_plan = None
        if self.supplies is not None and hasattr(self.supplies, "needs_restock"):
            try:
                restock_plan = self.supplies.needs_restock()
            except Exception:
                restock_plan = None
        if getattr(self.combat, "hunger_pending", False):
            lacks.append("hungry")
        if getattr(self.combat, "thirst_pending", False):
            lacks.append("thirsty")

        res_type = str(player_state.get("resource_type") or "mana").lower()
        res_cur = player_state.get("resource_cur")
        res_max = player_state.get("resource_max")
        hp_cur = player_state.get("hp_cur")
        hp_max = player_state.get("hp_max")

        uses_bp = (
            bool(self.survival.uses_blood_points())
            if self.survival is not None and hasattr(self.survival, "uses_blood_points")
            else (res_type == "bp")
        )
        hp_low = hp_cur is not None and hp_max and int(hp_max) > 0 and (float(hp_cur) / float(hp_max)) < 0.70
        res_low = (
            res_cur is not None
            and res_max
            and int(res_max) > 0
            and not uses_bp
            and (float(res_cur) / float(res_max)) < 0.30
        )
        if uses_bp and res_cur is not None:
            bp_low = (int(res_cur) <= 15) or (res_max and int(res_max) > 0 and (float(res_cur) / float(res_max)) < 0.40)
            if bp_low:
                lacks.append("low_bp")
            else:
                satisfied.append("bp_ok")
        if hp_low or res_low:
            lacks.append("low_hp_or_res")
        else:
            satisfied.append("vitals_ok")

        prac = int(player_state.get("practice_points") or 0)
        if prac > 0 and self.skills is not None and hasattr(self.skills, "get_untrained_unlocked_skills"):
            try:
                if self.skills.get_untrained_unlocked_skills(respect_practice_cap=True):
                    lacks.append("pending_training")
            except Exception:
                pass

        try:
            if self.db.get_kv("carry_relief_needed"):
                lacks.append("carry_relief")
        except Exception:
            pass

        if self.survival is not None and hasattr(self.survival, "corpse_time_remaining"):
            try:
                if self.survival.corpse_time_remaining() is not None:
                    lacks.append("corpse_recovery")
            except Exception:
                pass

        # Reachable gear source assessment
        gear_action = "satisfied"
        gear_candidate: Optional[dict[str, Any]] = None
        if not gear_satisfied:
            if (
                self.bootstrap is not None
                and hasattr(self.bootstrap, "can_acquire_hilorex_gear")
                and self.bootstrap.can_acquire_hilorex_gear(player_state)
            ):
                gear_action = "hilorex_opportunistic"
            elif hasattr(self.equipment, "find_reachable_gear_upgrade"):
                cand = self.equipment.find_reachable_gear_upgrade(
                    player_state, mapper=self.mapper, supplies=self.supplies
                )
                if cand is not None:
                    gear_action = str(cand.get("action") or "equip_inventory_or_bag")
                    gear_candidate = cand
                else:
                    gear_action = "none_reachable"
            else:
                gear_action = "none_reachable"

        level = int(player_state.get("level") or 1)
        eligible_quest = (
            self.quests.get_next_eligible_quest(player_state)
            if self.quests is not None
            else None
        )
        cat_quest = None
        if (
            eligible_quest is None
            and level >= min(self.quest_priority_min_level, 100)
            and self.quests is not None
            and hasattr(self.quests, "choose_best_catalog_quest")
        ):
            try:
                cat_quest = self.quests.choose_best_catalog_quest(player_state)
            except Exception:
                cat_quest = None

        max_mortal = (
            self.mastery._effective_max_mortal_level()
            if self.mastery is not None and hasattr(self.mastery, "_effective_max_mortal_level")
            else 100
        )
        if level >= max_mortal and (
            eligible_quest is not None or cat_quest is not None or self.mastery is not None
        ):
            recommended_goal = "questing"
        elif gear_action in ("hilorex_opportunistic", "equip_inventory_or_bag", "buy_shop"):
            recommended_goal = "gear_up"
        elif level >= max_mortal:
            recommended_goal = "questing"
        else:
            recommended_goal = "leveling"

        knowledge_summary: dict[str, Any] = {}
        if self.knowledge is not None and hasattr(self.knowledge, "get_coverage_summary"):
            try:
                knowledge_summary = self.knowledge.get_coverage_summary()
            except Exception:
                knowledge_summary = {}

        lack_txt = ", ".join(lacks) if lacks else "none"
        ok_txt = ", ".join(satisfied) if satisfied else "none"
        summary = f"lack=[{lack_txt}] ok=[{ok_txt}]"
        return {
            "lacks": lacks,
            "satisfied": satisfied,
            "summary": summary,
            "has_weapon": has_weapon,
            "armor_count": armor_count,
            "gear_satisfied": gear_satisfied,
            "needs_gear": not gear_satisfied,
            "gear_action": gear_action,
            "gear_candidate": gear_candidate,
            "survival_basics": {
                "heal_charges": heal_charges,
                "heal_spell_casts": spell_heal_casts,
                "food_count": food_count,
                "water_count": water_count,
                "recall_available": recall_available,
                "can_restock_affordable": restock_plan is not None,
            },
            "knowledge_summary": knowledge_summary,
            "recommended_goal": recommended_goal,
        }

    def _ready_clerk_in_current_room(self, player_state: dict[str, Any]) -> Optional[dict[str, Any]]:
        if self.quests is None:
            return None
        cur_key = player_state.get("room_key")
        if not cur_key:
            return None
        giver = self.db.get_quest_giver_by_room(cur_key)
        if not giver or not giver.get("requested_phrase"):
            return None
        ok_accept, _ = self.quests.can_accept_new_quest(player_state)
        if not ok_accept:
            return None
        if self.quests.gate.is_on_cooldown(f"quest:clerk:{cur_key}"):
            return None
        # Do not repeatedly solicit the same clerk while an open quest from that clerk is already tracked
        active_from_clerk = [
            q
            for q in self.db.get_quests()
            if q.get("giver_room_key") == cur_key and q.get("status") in ("pending", "in_progress")
        ]
        if active_from_clerk:
            return None
        return giver

    def _quest_comparison_meta(self) -> dict[str, Any]:
        if self.learning is None or not hasattr(self.learning, "get_quest_metrics"):
            return {}
        try:
            m = self.learning.get_quest_metrics()
            return {
                "quest_xp_per_hour": m.get("quest_xp_per_hour", 0.0),
                "best_hunting_xp_per_hour": m.get("best_hunting_xp_per_hour", 0.0),
                "quest_beats_hunting": bool(m.get("quest_beats_hunting", False)),
            }
        except Exception:
            return {}

    def _quest_reward_goal_matches(self, player_state: dict[str, Any]) -> dict[str, Any]:
        """Check whether gear wants/wishlist or active hunting goal points to an eligible quest reward or quest mob."""
        char_lvl = int(player_state.get("level") or 1)

        def _is_eligible_reward_quest_source(raw_src: Any) -> Optional[str]:
            clean_src = re.sub(r"^quest:", "", str(raw_src or "").strip(), flags=re.IGNORECASE).strip()
            if not clean_src:
                return None
            q_rec = self.db.get_quest(clean_src)
            if q_rec and str(q_rec.get("status") or "").lower() in ("completed", "abandoned", "needs_review"):
                return None
            cq = self.db.get_quest_catalog_entry(clean_src)
            if cq is not None:
                if not int(cq.get("puzzle_solvable", 1)) or int(cq.get("needs_review") or 0) == 1:
                    return None
                m_sug = re.search(r"\d+", str(cq.get("suggested_level") or ""))
                sug_lvl = int(m_sug.group(0)) if m_sug else None
                in_prog = bool(q_rec and str(q_rec.get("status") or "").lower() in ("in_progress", "active"))
                if sug_lvl is not None and sug_lvl > char_lvl and not in_prog:
                    return None
            return clean_src

        quest_sources: list[str] = []
        for w in self.db.get_gear_want_list():
            if int(w.get("acquired") or 0):
                continue
            src = w.get("source_name") or w.get("source_detail")
            if str(w.get("source_type") or "").lower() == "quest" and src:
                valid_src = _is_eligible_reward_quest_source(src)
                if valid_src and valid_src not in quest_sources:
                    quest_sources.append(valid_src)
        for w in self.db.get_gear_wishlist(limit=10):
            if str(w.get("source_type") or "").lower() == "quest" and w.get("source_name"):
                valid_src = _is_eligible_reward_quest_source(w["source_name"])
                if valid_src and valid_src not in quest_sources:
                    quest_sources.append(valid_src)

        hunt_target = str(self.db.get_kv("active_hunt_target") or "").strip().lower()
        hunt_quest_match: Optional[str] = None
        if hunt_target:
            for q in self.db.get_quests():
                if str(q.get("status") or "").lower() in ("completed", "abandoned", "needs_review"):
                    continue
                tmob = str(q.get("target_mob") or "").strip().lower()
                if tmob and (hunt_target == tmob or hunt_target in tmob or tmob in hunt_target):
                    hunt_quest_match = str(q["name"])
                    break
            if hunt_quest_match is None:
                for cq in self.db.get_quest_catalog():
                    if not int(cq.get("puzzle_solvable", 1)):
                        continue
                    lm = str(cq.get("linked_mobs_json") or "").lower()
                    if hunt_target in lm or hunt_target in str(cq.get("story_text") or "").lower():
                        hunt_quest_match = str(cq.get("title") or cq.get("keyword") or "")
                        break

        return {
            "active": bool(quest_sources),
            "quest_gear_sources": quest_sources,
            "hunt_quest_match": hunt_quest_match,
        }

    def _wrap_mastery_task(self, m_task: dict[str, Any]) -> PlannedTask:
        meta = dict(m_task.get("metadata") or {})
        if m_task.get("action"):
            meta.setdefault("action", m_task["action"])
        return PlannedTask(
            task_type=str(m_task["task_type"]),
            category=str(m_task.get("category") or "mastery"),
            reason=str(m_task.get("reason") or "Mastery completionist sweep"),
            target=m_task.get("target"),
            metadata=meta,
        )

    def _mob_is_consider_verified(self, mob_name: str) -> bool:
        clean = mob_name.strip()
        if not clean:
            return False
        import re as _re

        bare = _re.sub(r"^(?:a|an|the|some)\s+", "", clean, flags=_re.IGNORECASE).strip()
        row = self.db.conn.execute(
            "SELECT consider_text FROM mobs WHERE LOWER(name) IN (LOWER(?), LOWER(?)) LIMIT 1",
            (clean, bare),
        ).fetchone()
        return bool(row and str(row["consider_text"] or "").strip())

    def _find_local_starter_cartobot_frontier(
        self,
        player_state: dict[str, Any],
        *,
        max_path_steps: int = 6,
    ) -> Optional[dict[str, Any]]:
        """Pick the nearest safe, unvisited Keep room using room-level Cartobot flags.

        Do not reject every Keep room because the area's average mob level is
        high. The area metadata spans several sub-zones; evaluate each candidate
        room and every destination along its proposed path independently.
        """
        try:
            level = int(player_state.get("level") or 0)
        except (TypeError, ValueError):
            return None
        area = str(player_state.get("room_area") or "").strip().lower()
        current_key = str(player_state.get("room_key") or "").strip()
        if not (1 <= level <= 5) or area != "hobgoblin keep" or not current_key:
            return None

        try:
            _adjacency, room_meta = self.db.get_unified_adjacency(
                include_cartobot=True,
                include_unverified=True,
            )
        except Exception:
            return None
        if not room_meta:
            return None

        unsafe_flag_tokens = {
            "danger", "aggro", "boss", "death", "trap",
            "no-fight", "nofight", "healer", "hub", "no-combat",
        }

        def room_is_safe(meta: dict[str, Any]) -> bool:
            if (
                int(meta.get("dangerous") or 0)
                or int(meta.get("aggro_on_entry") or 0)
                or int(meta.get("is_trap_pocket") or 0)
                or bool(meta.get("is_healer"))
                or bool(meta.get("is_no_fight"))
                or bool(meta.get("is_hub_room"))
            ):
                return False
            flags = str(meta.get("cartobot_flags") or "").lower()
            tokens = {
                token for token in re.split(r"[,;/|\s]+", flags.replace("_", "-"))
                if token
            }
            if tokens & unsafe_flag_tokens:
                return False
            rec_min = meta.get("rec_min_level")
            if rec_min is not None and int(rec_min) > level + 2:
                return False
            return True

        from dod_bot_pkg.mapper import find_shortest_path

        now_utc = time.time()
        candidates: list[dict[str, Any]] = []
        for room_key, meta in room_meta.items():
            if str(meta.get("area") or "").strip().lower() != "hobgoblin keep":
                continue
            try:
                vnum = int(meta.get("vnum") or 0)
            except (TypeError, ValueError):
                continue
            if not vnum or str(room_key) == current_key or int(meta.get("visited") or 0) == 1:
                continue
            if not room_is_safe(meta):
                continue

            path = find_shortest_path(
                self.db,
                current_key,
                str(room_key),
                avoid_dangerous=True,
                char_level=level,
                now_utc=now_utc,
                allow_cartobot=True,
                include_unverified=True,
                repository_death_room_penalty=100,
            )
            if not path or len(path) > max(1, int(max_path_steps)):
                continue
            if any(
                not room_is_safe(room_meta.get(str(step_key)) or {})
                for _direction, step_key in path
            ):
                continue
            candidates.append({
                "room_key": str(room_key),
                "vnum": vnum,
                "title": str(meta.get("title") or f"Room {vnum}"),
                "path": [(str(direction), str(step_key)) for direction, step_key in path],
                "path_length": len(path),
                "cartobot_visits": int(meta.get("cartobot_visits") or 0),
                "area": str(meta.get("area") or ""),
            })

        if not candidates:
            return None
        candidates.sort(
            key=lambda item: (
                int(item["path_length"]),
                -int(item["cartobot_visits"]),
                int(item["vnum"]),
            )
        )
        return candidates[0]

    def _has_reachable_safe_unexplored_exit(self, player_state: dict[str, Any]) -> bool:
        if not hasattr(self.db, "find_rooms_with_unexplored_exits"):
            return False
        unexp_rooms = self.db.find_rooms_with_unexplored_exits()
        if not unexp_rooms:
            return False
        cur_key = player_state.get("room_key")
        lvl = int(player_state["level"]) if player_state.get("level") is not None else None
        from dod_bot_pkg.mapper import find_shortest_path

        for rk in unexp_rooms:
            rm = self.db.get_room(rk)
            if not rm or int(rm.get("dangerous") or 0) == 1 or int(rm.get("aggro_on_entry") or 0) == 1:
                continue
            area = str(rm.get("area") or "")
            if self.area_readiness is not None and area:
                try:
                    if not self.area_readiness.evaluate_area_for_mapping(area).safe:
                        continue
                except Exception:
                    pass
            if not cur_key or rk == cur_key:
                return True
            path = find_shortest_path(
                self.db,
                str(cur_key),
                str(rk),
                avoid_dangerous=True,
                char_level=lvl,
            )
            if path is not None:
                return True
        return False

    def plan_next_task(self, player_state: dict[str, Any]) -> PlannedTask:
        guided_priorities = self.get_knowledge_guided_priorities(player_state)
        k_ctx = dict(guided_priorities.get("knowledge_context") or {})
        task = self._plan_next_task_impl(player_state, k_ctx)
        meta = dict(task.metadata or {})
        meta.setdefault("knowledge_context", k_ctx)
        task.metadata = meta
        return task

    def _plan_starter_gear_route(
        self,
        player_state: dict[str, Any],
        knowledge_context: dict[str, Any],
    ) -> Optional[PlannedTask]:
        """Route incomplete starter gear using the unified local + Cartobot map."""
        try:
            level = int(player_state.get("level") or 0)
            room_vnum = int(player_state.get("room_vnum") or 0)
        except (TypeError, ValueError):
            return None
        if not (1 <= level <= 5) or self.mapper is None:
            return None
        area = str(player_state.get("room_area") or "").strip().lower()
        if area != "hobgoblin keep" or room_vnum not in (1715, 1716, 1729, 1730, 1731, 1732):
            return None
        start_key = str(player_state.get("room_key") or "").strip()
        if not start_key:
            return None

        weapon_slots = {"wield", "wielded", "main_hand", "weapon", "dual_wield"}
        non_armor_slots = weapon_slots | {"light"}
        equipped = self.db.get_equipped_gear()
        has_weapon = any(
            str(row.get("slot") or "").strip().lower() in weapon_slots for row in equipped
        )
        armor_slots = {
            str(row.get("slot") or "").strip().lower()
            for row in equipped
            if str(row.get("slot") or "").strip().lower() not in non_armor_slots
        }
        has_starter_armor = len(armor_slots) >= 2
        chest_processed = bool(
            self.db.get_kv("starter_chest_processed")
            or self.db.get_kv("starter_chest_empty_verified")
            or has_starter_armor
        )
        if not chest_processed:
            goal_vnum, goal_name = 1731, "starter chest"
        elif not has_weapon:
            goal_vnum, goal_name = 1732, "Gurg's Smithy"
        else:
            return None
        if room_vnum == goal_vnum:
            return None

        try:
            _, room_meta = self.db.get_unified_adjacency(
                include_cartobot=True,
                include_unverified=True,
            )
        except Exception:
            room_meta = {}
        candidates = [
            (str(key), meta) for key, meta in room_meta.items()
            if int(meta.get("vnum") or 0) == goal_vnum
        ]
        candidates.sort(
            key=lambda item: (
                bool(item[1].get("is_virtual_cartobot")),
                not bool(item[1].get("visited")),
                item[0],
            )
        )
        goal_key = candidates[0][0] if candidates else None
        if not goal_key:
            row = self.db.conn.execute(
                "SELECT name, area FROM cartobot_rooms WHERE vnum = ? LIMIT 1",
                (goal_vnum,),
            ).fetchone()
            if row:
                goal_key = f"{goal_vnum}::{row['name']}::{row['area']}"
        if not goal_key or goal_key == start_key:
            return None

        route_args = {
            "avoid_dangerous": True,
            "char_level": level,
            "now_utc": time.time(),
            "repository_death_room_penalty": 100,
        }
        path = find_shortest_path(self.db, start_key, goal_key, **route_args)
        uses_cartobot = False
        if path is None:
            path = find_shortest_path(
                self.db,
                start_key,
                goal_key,
                **route_args,
                allow_cartobot=True,
                include_unverified=True,
            )
            uses_cartobot = bool(path)
        if not path:
            return None
        return PlannedTask(
            task_type="travel",
            category="equipment",
            reason=f"Starter gear bootstrap: travel to {goal_name} (room {goal_vnum})",
            target=goal_key,
            metadata={
                "action": "starter_gear",
                "starter_goal": goal_name,
                "dest": {
                    "room_key": goal_key,
                    "path": list(path),
                    "uses_cartobot": uses_cartobot,
                },
                "path": list(path),
                "uses_cartobot": uses_cartobot,
                "knowledge_context": knowledge_context,
            },
        )

    def _plan_next_task_impl(
        self,
        player_state: dict[str, Any],
        k_ctx: dict[str, Any],
    ) -> PlannedTask:
        # 1. SURVIVAL & RECOVERY (highest priority)
        gate = getattr(self.survival, "gate", None)
        corpse_rem = self.survival.corpse_time_remaining()
        corpse_backed_off = bool(
            corpse_rem is not None
            and corpse_rem > 0.0
            and gate is not None
            and gate.is_on_cooldown("survival:corpse_recovery_backoff")
        )
        if corpse_rem is not None and not corpse_backed_off:
            info = self.db.get_kv("corpse_recovery") or {}
            return PlannedTask(
                task_type="corpse_recovery",
                category="survival",
                reason=f"Corpse timer active ({int(corpse_rem)}s remaining)",
                target=info.get("room_key"),
                metadata={"remaining_sec": corpse_rem, "room_vnum": info.get("room_vnum"), "knowledge_context": k_ctx},
            )

        if self.ladder is not None:
            roam = self.ladder.has_active_roaming_threat(player_state)
            if roam is not None:
                return PlannedTask(
                    task_type="roaming_retreat",
                    category="survival",
                    reason=f"Roaming aggro threat '{roam['mob_name']}' — retreating safely",
                    target=str(roam["mob_name"]),
                    metadata={"action": "retreat_roaming_aggro", "knowledge_context": k_ctx, **roam},
                )

        blood_low = (
            self.blood.is_low_bp()
            if self.blood is not None
            else False
        ) or self.survival.needs_early_bp_refill()
        if blood_low:
            bp_meta: dict[str, Any] = {"resource_cur": player_state.get("resource_cur"), "knowledge_context": k_ctx}
            if self.blood is not None:
                bp_meta.update(self.blood.get_bp_status())
            return PlannedTask(
                task_type="bp_refill",
                category="survival",
                reason="Blood points at or below low_bp threshold",
                metadata=bp_meta,
            )

        if getattr(self.combat, "hunger_pending", False) and not (
            gate is not None and gate.is_on_cooldown("survival:hunger_backoff")
        ):
            return PlannedTask(
                task_type="hunger",
                category="survival",
                reason="Character is hungry",
                metadata={"knowledge_context": k_ctx},
            )

        if getattr(self.combat, "thirst_pending", False) and not (
            gate is not None and gate.is_on_cooldown("survival:thirst_backoff")
        ):
            return PlannedTask(
                task_type="thirst",
                category="survival",
                reason="Character is thirsty",
                metadata={"knowledge_context": k_ctx},
            )

        in_combat = bool(player_state.get("in_combat"))
        if in_combat:
            kw = self._short_target_keyword(player_state=player_state)
            return PlannedTask(
                task_type="hunting",
                category="hunting",
                reason="Active combat in progress",
                target=kw,
                metadata={"knowledge_context": k_ctx},
            )

        if hasattr(self.survival, "compute_rest_threshold"):
            hunt_t = self.db.get_kv("active_hunt_target")
            rest_plan = self.survival.compute_rest_threshold(target_mob=hunt_t)
            if rest_plan.get("needs_rest"):
                return PlannedTask(
                    task_type="rest",
                    category="survival",
                    reason=f"Partial rest for next fight ({rest_plan.get('reason')})",
                    target=str(hunt_t) if hunt_t else None,
                    metadata={**rest_plan, "knowledge_context": k_ctx},
                )

        if self.area_readiness is not None:
            hunt_t = self.db.get_kv("active_hunt_target")
            res_chk = self.area_readiness.evaluate_resources_to_continue_leveling(
                area_name=player_state.get("room_area"),
                target_mob=str(hunt_t) if hunt_t else None,
            )
            if not res_chk.get("continue", True):
                rec_act = res_chk.get("recommended_action", "rest")
                if rec_act == "alert_prompt_max_hp":
                    return PlannedTask(
                        task_type="alert_prompt_max_hp",
                        category="survival",
                        reason="HP max unknown — configure prompt to show max HP",
                        metadata=res_chk,
                    )
                if rec_act == "refill_bp":
                    return PlannedTask(
                        task_type="bp_refill",
                        category="survival",
                        reason=f"AreaReadiness requires BP refill ({', '.join(res_chk.get('reasons') or [])})",
                        metadata=res_chk,
                    )
                if rec_act == "cast_heal":
                    return PlannedTask(
                        task_type="cast_heal",
                        category="survival",
                        reason=f"AreaReadiness recommends OOC heal ({', '.join(res_chk.get('reasons') or [])})",
                        target=str(hunt_t) if hunt_t else None,
                        metadata=res_chk,
                    )
                if rec_act == "restock_heals":
                    if self.supplies is not None:
                        restock_plan = self.supplies.needs_restock()
                        if restock_plan is not None:
                            return PlannedTask(
                                task_type="supplies_restock",
                                category="equipment",
                                reason="AreaReadiness: restocking heals/consumables",
                                metadata=restock_plan,
                            )
                    has_vital_deficit = any(
                        str(r).startswith(("hp_below_", "low_hp", "low_bp", "low_mv", "low_m", "low_mana", "low_psi"))
                        for r in (res_chk.get("reasons") or [])
                    )
                    if has_vital_deficit:
                        return PlannedTask(
                            task_type="rest",
                            category="survival",
                            reason=f"AreaReadiness rest for >=2 pulls ({', '.join(res_chk.get('reasons') or [])})",
                            target=str(hunt_t) if hunt_t else None,
                            metadata=res_chk,
                        )
                else:
                    return PlannedTask(
                        task_type="rest",
                        category="survival",
                        reason=f"AreaReadiness rest for >=2 pulls ({', '.join(res_chk.get('reasons') or [])})",
                        target=str(hunt_t) if hunt_t else None,
                        metadata=res_chk,
                    )

        # Resume in-progress dualclass class selection immediately after survival safety
        if self.mastery is not None and hasattr(self.mastery, "get_remort_state"):
            r_state = self.mastery.get_remort_state(player_state.get("char_name"))
            if r_state.get("stage") == "selecting_remort_class" and self.mastery.should_attempt_remort(player_state):
                sel_rem = self.mastery.select_remort_second_class(player_state)
                if sel_rem.get("selected_class"):
                    return PlannedTask(
                        task_type="mastery",
                        category="mastery",
                        reason=f"Completing dualclass selection into {sel_rem['selected_class']}",
                        target=str(sel_rem["selected_class"]),
                        metadata={
                            "action": "execute_remort",
                            "selected_class": sel_rem["selected_class"],
                            "first_class": sel_rem.get("first_class"),
                            "ineligible_enforced": sel_rem.get("ineligible_enforced", []),
                            "knowledge_context": k_ctx,
                        },
                    )

        # 2. STARTER EQUIPMENT (low-level Hobgoblin Keep bootstrap)
        # The repository contains the starter chest and Gurg smithy routines;
        # route to them before training/hunting when the current character
        # still lacks starter gear. The room actions themselves are executed
        # by BotOrchestrator once the live VNUM is confirmed.
        starter_route = self._plan_starter_gear_route(player_state, k_ctx)
        if starter_route is not None:
            return starter_route

        # In the starter Keep, do the first safe hunts before optional practice
        # once the character already has a real weapon and starter armor.
        try:
            early_level = int(player_state.get("level") or 0)
        except (TypeError, ValueError):
            early_level = 0
        early_area = str(player_state.get("room_area") or "").strip().lower()
        equipped_slots = {
            str(row.get("slot") or "").strip().lower()
            for row in self.db.get_equipped_gear()
        }
        early_weapon = bool(
            equipped_slots & {"wield", "wielded", "main_hand", "weapon", "dual_wield"}
        )
        early_armor = equipped_slots - {
            "wield", "wielded", "main_hand", "weapon", "dual_wield", "light"
        }
        prioritize_starter_hunting = (
            1 <= early_level <= 5
            and early_area == "hobgoblin keep"
            and early_weapon
            and len(early_armor) >= 2
        )

        # 3. TRAINING (unlocked untrained skills or available stat train_points)
        pts = player_state.get("practice_points")
        if not prioritize_starter_hunting and (pts is None or int(pts) > 0) and not (
            hasattr(self.skills, "is_skill_training_backed_off")
            and self.skills.is_skill_training_backed_off()
        ):
            untrained = self.skills.get_untrained_unlocked_skills(respect_practice_cap=True)
            if untrained:
                sk_g = self._query_unified(
                    str(untrained[0]["name"]),
                    domain="mechanic",
                    entity_type="spell",
                    player_state=player_state,
                )
                return PlannedTask(
                    task_type="training",
                    category="training",
                    reason=f"{len(untrained)} unlocked skill(s) below adept",
                    target=untrained[0]["name"],
                    metadata={
                        "action": "train_skills",
                        "untrained_count": len(untrained),
                        "knowledge_context": k_ctx,
                        "skill_guidance": {
                            "provenance_tier": sk_g.get("provenance_tier"),
                            "uncertainty_flags": sk_g.get("uncertainty_flags", []),
                        },
                    },
                )
        train_pts = int(player_state.get("train_points") or 0)
        if not prioritize_starter_hunting and train_pts > 0 and not (
            hasattr(self.skills, "is_stat_training_backed_off")
            and self.skills.is_stat_training_backed_off()
        ):
            return PlannedTask(
                task_type="training",
                category="training",
                reason=f"{train_pts} stat training session(s) available",
                target="train_stats",
                metadata={"action": "train_stats", "train_points": train_pts},
            )

        needs = self.assess_needs(player_state)

        # 3. CARRY / WEIGHT RELIEF (immediate safety before questing or looting)
        inv_count = int(player_state.get("inventory_count") or 0)
        carry_max = int(player_state.get("carrying_max") or 20)
        carry_backed_off = bool(
            hasattr(self.equipment, "is_carry_backoff_active")
            and self.equipment.is_carry_backoff_active()
        )
        near_carry = (carry_max >= 8 and inv_count >= max(1, carry_max - 2))
        if (not carry_backed_off) and (not self.equipment.can_carry_more() or near_carry):
            return PlannedTask(
                task_type="equipment",
                category="equipment",
                reason=f"Inventory near/at carry or weight limit ({inv_count}/{carry_max})",
                metadata={"action": "manage_carry"},
            )

        level = int(player_state.get("level") or 1)
        max_mortal = (
            self.mastery._effective_max_mortal_level()
            if self.mastery is not None and hasattr(self.mastery, "_effective_max_mortal_level")
            else 100
        )
        bottleneck_active = bool(
            self.learning is not None
            and hasattr(self.learning, "is_bottleneck_level")
            and self.learning.is_bottleneck_level(level)
        )
        reward_goal = self._quest_reward_goal_matches(player_state)
        high_level_quests = (
            (level >= self.quest_priority_min_level)
            or (level >= max_mortal)
            or bottleneck_active
            or bool(reward_goal["active"])
        )
        quest_cmp = self._quest_comparison_meta()
        eligible_quest = (
            self.quests.get_next_eligible_quest(player_state)
            if self.quests is not None
            else None
        )
        ready_clerk = self._ready_clerk_in_current_room(player_state)

        # At max mortal level (100+): trigger autonomous remort (`dualclass`) when enabled and not yet dualclassed
        if (
            level >= max_mortal
            and self.mastery is not None
            and hasattr(self.mastery, "should_attempt_remort")
            and self.mastery.should_attempt_remort(player_state)
        ):
            sel_rem = self.mastery.select_remort_second_class(player_state)
            if sel_rem.get("selected_class"):
                return PlannedTask(
                    task_type="mastery",
                    category="mastery",
                    reason=(
                        f"Class 1 reached max mortal Lv{level}: executing remort (`dualclass`) "
                        f"into {sel_rem['selected_class']}"
                    ),
                    target=str(sel_rem["selected_class"]),
                    metadata={
                        "action": "execute_remort",
                        "selected_class": sel_rem["selected_class"],
                        "first_class": sel_rem.get("first_class"),
                        "ineligible_enforced": sel_rem.get("ineligible_enforced", []),
                        "knowledge_context": k_ctx,
                    },
                )

        # At max mortal level (100+): right after Survival/Recovery & Training/Carry,
        # prioritize Questing FIRST (in_progress/pending -> solvable quest_catalog -> safe quest hubs/clerks/questmaster).
        if level >= max_mortal:
            if ready_clerk is not None:
                return PlannedTask(
                    task_type="quest",
                    category="quest",
                    reason=f"Passing safe quest clerk '{ready_clerk['mob_name']}'",
                    target=ready_clerk["room_key"],
                    metadata={
                        "action": "request_clerk",
                        "room_key": ready_clerk["room_key"],
                        "phrase": ready_clerk["requested_phrase"],
                        "bottleneck_bypass": bottleneck_active,
                        **quest_cmp,
                    },
                )
            if self.quests is not None:
                quest_action = "mastery_quest" if self.mastery is not None else "execute_quest"
                if eligible_quest is not None:
                    return PlannedTask(
                        task_type="quest",
                        category="quest",
                        reason=f"Max-mortal questing: {eligible_quest['name']}",
                        target=eligible_quest["name"],
                        metadata={
                            "action": quest_action,
                            "quest_name": eligible_quest["name"],
                            "target_mob": eligible_quest.get("target_mob"),
                            "target_area": eligible_quest.get("target_area"),
                            **quest_cmp,
                        },
                    )
                if hasattr(self.quests, "choose_best_catalog_quest") and hasattr(
                    self.quests, "plan_catalog_quest"
                ):
                    cat_entry = self.quests.choose_best_catalog_quest(
                        player_state,
                        gear_upgrades_wanted=bool(reward_goal["quest_gear_sources"]) or None,
                    )
                    if cat_entry is not None:
                        planned_q = self.quests.plan_catalog_quest(cat_entry, player_state=player_state)
                        if planned_q is not None:
                            chosen_q = self.quests.get_next_eligible_quest(player_state) or planned_q
                            return PlannedTask(
                                task_type="quest",
                                category="quest",
                                reason=f"Max-mortal catalog quest: {chosen_q['name']}",
                                target=chosen_q["name"],
                                metadata={
                                    "action": quest_action,
                                    "quest_name": chosen_q["name"],
                                    "catalog_keyword": cat_entry.get("keyword"),
                                    "target_mob": chosen_q.get("target_mob"),
                                    "target_area": chosen_q.get("target_area"),
                                    **quest_cmp,
                                },
                            )
                if hasattr(self.quests, "find_nearest_safe_quest_acceptor"):
                    acceptor = self.quests.find_nearest_safe_quest_acceptor(
                        player_state,
                        mapper=self.mapper,
                        area_readiness=self.area_readiness,
                    )
                    if acceptor is not None:
                        if int(acceptor.get("path_len") or 0) == 0:
                            if acceptor.get("mode") == "questmaster":
                                return PlannedTask(
                                    task_type="quest",
                                    category="quest",
                                    reason=f"Max-mortal questing: requesting quest from '{acceptor['mob_name']}'",
                                    target=str(acceptor["room_key"]),
                                    metadata={
                                        "action": "request_questmaster",
                                        "mode": "questmaster",
                                        "room_key": acceptor["room_key"],
                                        **quest_cmp,
                                    },
                                )
                            return PlannedTask(
                                task_type="quest",
                                category="quest",
                                reason=f"Max-mortal questing: requesting quest from clerk '{acceptor['mob_name']}'",
                                target=str(acceptor["room_key"]),
                                metadata={
                                    "action": "request_clerk",
                                    "mode": "clerk",
                                    "room_key": acceptor["room_key"],
                                    "phrase": acceptor.get("phrase"),
                                    **quest_cmp,
                                },
                            )
                        return PlannedTask(
                            task_type="quest",
                            category="quest",
                            reason=(
                                f"Max-mortal questing: routing to safe {acceptor['mode']} "
                                f"in {acceptor.get('title') or acceptor['room_key']} ({acceptor.get('area') or 'Unknown'})"
                            ),
                            target=str(acceptor["room_key"]),
                            metadata={
                                "action": "route_quest_hub",
                                "mode": acceptor["mode"],
                                "hub": {
                                    "room_key": acceptor["room_key"],
                                    "title": acceptor.get("title"),
                                    "area": acceptor.get("area"),
                                },
                                "path": acceptor.get("path") or [],
                                **quest_cmp,
                            },
                        )

        # 3b. EQUIPMENT & SUPPLIES (pending unidentified items, bag/shop upgrades, restock, hub services)
        flagged_unid_raw = self.db.get_kv("unidentified_items_flagged", []) or []
        deferred_map = self.db.get_kv("unidentified_items_deferred", {}) or {}
        now_mono = float(self.equipment._clock()) if hasattr(self.equipment, "_clock") else 0.0
        flagged_unid = [
            x for x in flagged_unid_raw
            if str(x).strip().lower() not in {"", "here", "there", "ground", "floor", "wall", "none"}
            and float(deferred_map.get(str(x).strip().lower(), 0.0) or 0.0) <= now_mono
        ]
        if flagged_unid and (
            not hasattr(self.equipment, "is_identify_capable")
            or self.equipment.is_identify_capable()
        ):
            return PlannedTask(
                task_type="equipment",
                category="equipment",
                reason=f"Pending unidentified item: {flagged_unid[0]}",
                target=str(flagged_unid[0]),
                metadata={"action": "identify"},
            )

        if (
            needs.get("gear_action") == "equip_inventory_or_bag"
            and isinstance(needs.get("gear_candidate"), dict)
        ):
            bag_cand = dict(needs["gear_candidate"])
            return PlannedTask(
                task_type="equipment",
                category="equipment",
                reason=f"Equipping reachable upgrade from bag: {bag_cand['item_name']}",
                target=str(bag_cand["item_name"]),
                metadata={**bag_cand, "action": "equip_from_bag"},
            )

        phase_gating = self.enforce_catalogue_phase or bool(
            self.db.get_kv("catalogue_phase_gating_enabled")
        )
        cat_phase = (
            self.catalogue.get_bracket_phase(player_state.get("level"))
            if (phase_gating and self.catalogue is not None)
            else None
        )

        gear_data_gate_skipped = (
            hasattr(self.equipment, "has_sufficient_item_data")
            and not self.equipment.has_sufficient_item_data()
        )
        if gear_data_gate_skipped and hasattr(self.equipment, "_record_data_gate_skip"):
            self.equipment._record_data_gate_skip("gear_run")
        if (
            cat_phase != "learning"
            and not gear_data_gate_skipped
            and hasattr(self.equipment, "evaluate_gear_run")
        ):
            gear_cand = self.equipment.evaluate_gear_run(
                bosses=self.bosses,
                respect_phase=phase_gating,
            )
            if gear_cand is not None:
                return PlannedTask(
                    task_type="gear_run",
                    category="equipment",
                    reason=(
                        f"High-value safe gear upgrade: {gear_cand['item_name']} "
                        f"(+{gear_cand['upgrade_value']} via {gear_cand['source_type']})"
                    ),
                    target=str(gear_cand["item_name"]),
                    metadata={"action": "gear_run", **gear_cand},
                )
            if (
                needs.get("needs_gear")
                and needs.get("gear_action") == "buy_shop"
                and isinstance(needs.get("gear_candidate"), dict)
            ):
                shop_cand = dict(needs["gear_candidate"])
                return PlannedTask(
                    task_type="gear_run",
                    category="equipment",
                    reason=(
                        f"Acquiring needed gear from shop: {shop_cand['item_name']} "
                        f"({shop_cand.get('source_name')})"
                    ),
                    target=str(shop_cand["item_name"]),
                    metadata={**shop_cand, "action": "gear_run"},
                )

        if self.supplies is not None:
            restock_plan = self.supplies.needs_restock()
            if restock_plan is not None:
                return PlannedTask(
                    task_type="supplies_restock",
                    category="equipment",
                    reason=f"Restocking supplies ({', '.join(restock_plan['deficits'].keys())})",
                    metadata=restock_plan,
                )

        if self.knat_survey is not None and self.knat_survey.needs_survey(player_state):
            return PlannedTask(
                task_type="survey",
                category="equipment",
                reason="First-arrival Knat street survey",
                target="Knat",
                metadata={"action": "knat_survey"},
            )

        if self.knat_survey is not None and hasattr(self.knat_survey, "needs_hub_service"):
            hub_svc = self.knat_survey.needs_hub_service(player_state)
            if hub_svc is not None:
                return PlannedTask(
                    task_type="survey",
                    category="equipment",
                    reason=str(hub_svc["reason"]),
                    target=str(hub_svc["room_key"]),
                    metadata={"action": "knat_service", **hub_svc},
                )

        # 4. QUESTS (level-gated priority, bottleneck bypass, reward goals, quest_catalog & endgame mode)
        if ready_clerk is not None:
            return PlannedTask(
                task_type="quest",
                category="quest",
                reason=f"Passing safe quest clerk '{ready_clerk['mob_name']}'",
                target=ready_clerk["room_key"],
                metadata={
                    "action": "request_clerk",
                    "room_key": ready_clerk["room_key"],
                    "phrase": ready_clerk["requested_phrase"],
                    "bottleneck_bypass": bottleneck_active,
                    **quest_cmp,
                },
            )

        if (
            self.mastery is not None
            and self.mastery.is_endgame_mode(player_state)
        ):
            endgame_task = self.mastery.choose_next_completionist_task(player_state)
            if endgame_task is not None:
                return self._wrap_mastery_task(endgame_task)

        # Materialize an eligible quest_catalog entry when quests are prioritized
        if (
            eligible_quest is None
            and high_level_quests
            and self.quests is not None
            and hasattr(self.quests, "choose_best_catalog_quest")
            and hasattr(self.quests, "plan_catalog_quest")
        ):
            cat_entry = self.quests.choose_best_catalog_quest(
                player_state,
                gear_upgrades_wanted=bool(reward_goal["quest_gear_sources"]) or None,
            )
            if cat_entry is not None:
                planned_q = self.quests.plan_catalog_quest(cat_entry, player_state=player_state)
                if planned_q is not None:
                    eligible_quest = self.quests.get_next_eligible_quest(player_state) or planned_q

        if eligible_quest is not None:
            is_starter = bool(
                hasattr(self.quests, "is_starter_quest")
                and self.quests.is_starter_quest(eligible_quest)
            )
            ladder_blocks_direct_quest = False
            if is_starter and self.bosses is not None and hasattr(self.bosses, "select_keep_ladder_target"):
                ladder = self.bosses.select_keep_ladder_target(player_state)
                if ladder.get("stage") in ("orc_thief", "gorstal", "level_up_keep"):
                    ladder_blocks_direct_quest = not high_level_quests
                    if self.hunting is None:
                        return PlannedTask(
                            task_type="hunting",
                            category="hunting",
                            reason=f"Keep ladder step '{ladder['stage']}' -> {ladder['target']} (gate Lv{ladder['gate_level']})",
                            target=str(ladder["target"]),
                            metadata={"action": ladder["action"], "keep_ladder": ladder},
                        )
                    resolved_ladder = self._plan_resolved_hunt(
                        str(ladder["target"]),
                        player_state,
                        reason_prefix=f"Keep ladder step '{ladder['stage']}' -> {ladder['target']} (gate Lv{ladder['gate_level']})",
                        preferred_area=str(eligible_quest.get("target_area") or "Hobgoblin Keep"),
                        extra_meta={"keep_action": ladder["action"], "keep_ladder": ladder},
                        allow_fallback=True,
                    )
                    if resolved_ladder is not None:
                        return resolved_ladder
                if ladder.get("stage") == "yigos" and self.db.is_item_kept("a black key"):
                    locked_keep = self.db.conn.execute(
                        """
                        SELECT re.from_room_key, re.direction FROM room_exits re
                        JOIN rooms r ON r.room_key = re.from_room_key
                        WHERE LOWER(r.area) LIKE '%hobgoblin keep%' AND re.is_locked = 1
                        LIMIT 1
                        """
                    ).fetchone()
                    if locked_keep:
                        return PlannedTask(
                            task_type="quest",
                            category="quest",
                            reason="Unlock Keep door with a black key to reach Yigos",
                            target=eligible_quest["name"],
                            metadata={
                                "action": "unlock_keep_door",
                                "room_key": locked_keep["from_room_key"],
                                "direction": locked_keep["direction"],
                                "key_name": "a black key",
                            },
                        )

            if high_level_quests or (is_starter and not ladder_blocks_direct_quest):
                return PlannedTask(
                    task_type="quest",
                    category="quest",
                    reason=(
                        f"Bottleneck Lv{level} bypass quest: {eligible_quest['name']}"
                        if bottleneck_active and level < self.quest_priority_min_level
                        else f"Executing quest: {eligible_quest['name']}"
                    ),
                    target=eligible_quest["name"],
                    metadata={
                        "target_mob": eligible_quest.get("target_mob"),
                        "target_area": eligible_quest.get("target_area"),
                        "starter": is_starter,
                        "bottleneck_bypass": bottleneck_active,
                        "reward_goal_match": bool(reward_goal["active"]),
                        **quest_cmp,
                    },
                )

        if high_level_quests and self.quests is not None:
            if hasattr(self.quests, "find_nearest_safe_quest_acceptor"):
                acceptor = self.quests.find_nearest_safe_quest_acceptor(
                    player_state,
                    mapper=self.mapper,
                    area_readiness=self.area_readiness,
                )
                if acceptor is not None:
                    if int(acceptor.get("path_len") or 0) == 0 and acceptor.get("mode") == "questmaster":
                        return PlannedTask(
                            task_type="quest",
                            category="quest",
                            reason=f"Requesting quest from safe questmaster '{acceptor['mob_name']}'",
                            target=str(acceptor["room_key"]),
                            metadata={
                                "action": "request_questmaster",
                                "mode": "questmaster",
                                "room_key": acceptor["room_key"],
                                "bottleneck_bypass": bottleneck_active,
                                **quest_cmp,
                            },
                        )
                    if int(acceptor.get("path_len") or 0) > 0:
                        return PlannedTask(
                            task_type="quest",
                            category="quest",
                            reason=(
                                f"Routing to nearest safe quest hub: "
                                f"{acceptor.get('title') or acceptor['room_key']} ({acceptor.get('area') or 'Unknown'})"
                            ),
                            target=str(acceptor["room_key"]),
                            metadata={
                                "action": "route_quest_hub",
                                "mode": acceptor["mode"],
                                "hub": {
                                    "room_key": acceptor["room_key"],
                                    "title": acceptor.get("title"),
                                    "area": acceptor.get("area"),
                                },
                                "path": acceptor.get("path") or [],
                                "bottleneck_bypass": bottleneck_active,
                                **quest_cmp,
                            },
                        )
            elif self.mapper is not None and hasattr(self.mapper, "find_nearest_safe_quest_hub"):
                ok_accept, _ = self.quests.can_accept_new_quest(player_state)
                if ok_accept:
                    hub_res = self.mapper.find_nearest_safe_quest_hub(player_state.get("room_key"))
                    if hub_res is not None:
                        hub_room, path = hub_res
                        giver = self.db.get_quest_giver_by_room(hub_room["room_key"])
                        if (
                            giver
                            and giver.get("requested_phrase")
                            and not self.quests.gate.is_on_cooldown(f"quest:clerk:{hub_room['room_key']}")
                        ):
                            return PlannedTask(
                                task_type="quest",
                                category="quest",
                                reason=f"Routing to nearest safe quest hub: {hub_room['title']} ({hub_room['area']})",
                                target=hub_room["room_key"],
                                metadata={
                                    "action": "route_quest_hub",
                                    "mode": "clerk",
                                    "hub": hub_room,
                                    "path": path,
                                    "bottleneck_bypass": bottleneck_active,
                                    **quest_cmp,
                                },
                            )

        # 5. HUNTING & TRAVEL. In the level-1-to-5 Academy/Keep starter
        # corridor, discover nearby western exits before generic zone ranking
        # can relocate the character away from its intended first hunting area.
        current_area_low = str(player_state.get("room_area") or "").strip().lower()
        try:
            current_vnum = int(player_state.get("room_vnum") or 0)
        except (TypeError, ValueError):
            current_vnum = 0
        local_starter_area = (
            current_area_low.startswith("academy of hilorex")
            or current_area_low.startswith("hobgoblin keep")
            or current_vnum in (1713, 1715, 1716, 1605, 1729, 1730, 1731, 1732)
        )
        if self.hunting is not None and 1 <= level <= 5 and local_starter_area:
            local_mobs = self.hunting._mobs_in_current_room(player_state)
            safe_local_mob = any(
                not self.hunting.is_excluded_mob(
                    mob_name, player_state, room_key=player_state.get("room_key")
                )[0]
                for mob_name in local_mobs
            )
            known_mob_destination = self.hunting.find_mob_room_destination(player_state)
            if safe_local_mob:
                # A live-observed safe mob in this room beats generic remote
                # bottleneck/zone ranking. The orchestrator still runs the
                # normal pick/consider/combat safety pipeline before attacking.
                safe_ranked_local: list[tuple[float, int, str, dict[str, Any]]] = []
                for mob_name in local_mobs:
                    excluded, _ = self.hunting.is_excluded_mob(
                        mob_name, player_state, room_key=player_state.get("room_key")
                    )
                    if excluded:
                        continue
                    guidance = self._query_unified(
                        mob_name,
                        domain="combat_encounter",
                        entity_type="mob",
                        player_state=player_state,
                    )
                    if guidance.get("avoid_mob"):
                        continue
                    safe_ranked_local.append((
                        self.hunting.score_mob_xp_per_min(mob_name, player_state),
                        0 if self._mob_is_consider_verified(mob_name) else 1,
                        mob_name,
                        guidance,
                    ))
                if safe_ranked_local:
                    safe_ranked_local.sort(key=lambda item: (-item[0], item[1], item[2]))
                    best_local = safe_ranked_local[0][2]
                    best_guidance = safe_ranked_local[0][3]
                    best_keyword = (
                        self._short_target_keyword(best_local, player_state=player_state)
                        or CombatEngine._keyword_from_mob(best_local)
                    )
                    return PlannedTask(
                        task_type="hunting",
                        category="hunting",
                        reason=f"Safe live mob in current Keep room: '{best_local}'",
                        target=best_keyword,
                        metadata={
                            "action": "pick_and_hunt",
                            "mob_name": best_local,
                            "knowledge_context": k_ctx,
                            "target_guidance": {
                                "provenance_tier": best_guidance.get("provenance_tier"),
                                "immune_actions": best_guidance.get("immune_actions", []),
                                "vulnerable_actions": best_guidance.get("vulnerable_actions", []),
                                "uncertainty_flags": best_guidance.get("uncertainty_flags", []),
                            },
                        },
                    )

            if not safe_local_mob and known_mob_destination is None:
                # Prefer short, room-level safe Cartobot frontiers. The whole
                # Keep's avg mob level may be high even when adjacent courtyard
                # rooms are appropriate for low-level exploration.
                local_frontier = self._find_local_starter_cartobot_frontier(player_state)
                if local_frontier is not None:
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        reason=(
                            "Explore next room-level safe Hobgoblin Keep frontier: "
                            f"{local_frontier['title']} (#{local_frontier['vnum']})"
                        ),
                        target="Hobgoblin Keep",
                        metadata={
                            "action": "relocate_zone",
                            "from_area": player_state.get("room_area"),
                            "to_area": "Hobgoblin Keep",
                            "path": list(local_frontier["path"]),
                            "starter_keep_frontier": local_frontier,
                            "uses_cartobot": True,
                        },
                    )
                if self._has_reachable_safe_unexplored_exit(player_state):
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        reason="Discover the nearby low-level Hobgoblin Keep hunting corridor before changing zones",
                        metadata={"action": "explore", "local_starter_corridor": True},
                    )

        if bottleneck_active and self.learning is not None:
            if hasattr(self.learning, "estimate_time_to_level_by_zone"):
                zone_ests = self.learning.estimate_time_to_level_by_zone(level)
                cur_area = str(player_state.get("room_area") or "").strip().lower()
                if zone_ests and zone_ests[0]["area"].strip().lower() != cur_area:
                    best_z = zone_ests[0]
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        reason=(
                            f"Bottleneck Lv{level}: switching to faster zone '{best_z['area']}' "
                            f"(est_ttl={best_z['est_time_to_level_sec']}s)"
                        ),
                        target=best_z["area"],
                        metadata={
                            "action": "relocate_zone",
                            "from_area": player_state.get("room_area"),
                            "to_area": best_z["area"],
                            "bottleneck_bypass": True,
                        },
                    )
            active_m = self.db.get_kv("active_hunt_target")
            cur_rk_chk = player_state.get("room_key")
            no_combat_cur = bool(
                cur_rk_chk
                and hasattr(self.db, "is_room_no_combat")
                and self.db.is_room_no_combat(cur_rk_chk)
            )
            if active_m and not no_combat_cur:
                return PlannedTask(
                    task_type="hunting",
                    category="hunting",
                    reason=f"Bottleneck Lv{level}: running variety cycle beyond '{active_m}'",
                    target=str(active_m),
                    metadata={"action": "variety_cycle", "bottleneck_bypass": True},
                )

        if self.ladder is not None:
            try:
                ladder_dec = self.ladder.evaluate_area_progression(
                    player_state,
                    learning=self.learning,
                    area_readiness=self.area_readiness,
                )
            except TypeError:
                ladder_dec = self.ladder.evaluate_area_progression(
                    player_state,
                    learning=self.learning,
                )
            if ladder_dec.get("should_switch") and ladder_dec.get("recommended_area"):
                rec_area = str(ladder_dec["recommended_area"])
                safe_switch = True
                if self.area_readiness is not None:
                    safe_switch = bool(self.area_readiness.evaluate_area_for_mapping(rec_area).safe)
                unreach_key = f"planner:unreachable_zone:{rec_area.strip().lower()}"
                for _g in (
                    getattr(self.combat, "gate", None),
                    getattr(self.ladder, "gate", None),
                    getattr(self.survival, "gate", None),
                ):
                    if _g is not None and _g.is_on_cooldown(unreach_key):
                        safe_switch = False
                        break
                if safe_switch:
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        reason=str(ladder_dec["reason"]),
                        target=rec_area,
                        metadata={
                            "action": "relocate_zone",
                            "from_area": player_state.get("room_area"),
                            "to_area": rec_area,
                            "ladder_decision": ladder_dec,
                        },
                    )

        if self.learning is not None:
            z_choice = self.learning.choose_best_zone(
                current_area=player_state.get("room_area"),
                player_level=player_state.get("level"),
            )
            if z_choice.should_switch and z_choice.recommended_area:
                safe_z = True
                if self.area_readiness is not None:
                    safe_z = bool(
                        self.area_readiness.evaluate_area_for_mapping(z_choice.recommended_area).safe
                    )
                unreach_z_key = f"planner:unreachable_zone:{str(z_choice.recommended_area).strip().lower()}"
                for _g in (
                    getattr(self.combat, "gate", None),
                    getattr(self.ladder, "gate", None),
                    getattr(self.survival, "gate", None),
                ):
                    if _g is not None and _g.is_on_cooldown(unreach_z_key):
                        safe_z = False
                        break
                if safe_z:
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        reason=z_choice.reason,
                        target=z_choice.recommended_area,
                        metadata={
                            "action": "relocate_zone",
                            "from_area": player_state.get("room_area"),
                            "to_area": z_choice.recommended_area,
                        },
                    )

        variety_mob = self.db.get_kv("variety_cycle_recommended_for")
        if variety_mob:
            return PlannedTask(
                task_type="hunting",
                category="hunting",
                reason=f"Repeat-kill XP penalty active for {variety_mob}; variety cycle needed",
                target=str(variety_mob),
                metadata={"action": "variety_cycle"},
            )

        hunt_target = self.db.get_kv("active_hunt_target")
        if hunt_target and self.supervisor is not None and self.supervisor.is_task_blacklisted(f"hunt:{str(hunt_target).lower()}"):
            hunt_target = None
        if hunt_target and self.knat_survey is not None and self.knat_survey.is_guard_mob(str(hunt_target)):
            if not self.knat_survey.can_attack_guard()[0]:
                hunt_target = None
        if hunt_target and self.hunting is not None:
            excl_h, _ = self.hunting.is_excluded_mob(str(hunt_target), player_state, room_key=player_state.get("room_key"))
            if excl_h:
                hunt_target = None
        if hunt_target and (self.knowledge is not None or self.world_intel is not None):
            ug_h = self._query_unified(
                str(hunt_target),
                domain="combat_encounter",
                entity_type="mob",
                player_state=player_state,
            )
            if ug_h.get("avoid_mob"):
                hunt_target = None
        if hunt_target:
            target_low = str(hunt_target).strip().lower()
            if self.bosses is not None and "ankheg" in target_low and hasattr(self.bosses, "can_farm_ankheg"):
                ok_farm, farm_reason = self.bosses.can_farm_ankheg(player_state)
                if not ok_farm:
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        reason=f"Ankheg farming blocked ({farm_reason}); levelling safely instead",
                        target=player_state.get("room_area"),
                        metadata={
                            "action": "levelling_goal",
                            "blocked_boss": str(hunt_target),
                            "reasons": [farm_reason],
                        },
                    )
            if self.bosses is not None and (
                "gorstal" in target_low
                or (("yigos" in target_low) and (self.enforce_catalogue_phase or bool(self.db.get_kv("keep_ladder_enforced"))))
            ) and hasattr(self.bosses, "can_attempt_keep_mob"):
                chk_keep = self.bosses.can_attempt_keep_mob(
                    str(hunt_target),
                    target_room_key=player_state.get("room_key"),
                    respect_readiness=True,
                )
                if not chk_keep["allowed"]:
                    ladder = self.bosses.select_keep_ladder_target(player_state)
                    if self.hunting is None or not ladder.get("target") or ladder["target"].lower() == target_low:
                        return PlannedTask(
                            task_type="hunting" if ladder.get("target") and ladder["target"].lower() != target_low else "travel",
                            category="hunting",
                            reason=f"Keep ladder gate blocked '{hunt_target}' ({chk_keep['reason']}); training on {ladder.get('target')}",
                            target=str(ladder.get("target") or player_state.get("room_area")),
                            metadata={"action": ladder.get("action", "levelling_goal"), "keep_ladder": ladder},
                        )
                    resolved_k = self._plan_resolved_hunt(
                        str(ladder["target"]),
                        player_state,
                        reason_prefix=f"Keep ladder gate blocked '{hunt_target}' ({chk_keep['reason']}); training on {ladder.get('target')}",
                        preferred_area=str(player_state.get("room_area") or "Hobgoblin Keep"),
                        extra_meta={"keep_ladder": ladder},
                        allow_fallback=True,
                        clear_kv_on_unavailable=False,
                    )
                    if resolved_k is not None:
                        return resolved_k
                    self.db.set_kv("active_hunt_target", None)
                    self.db.set_kv("active_hunt_keyword", None)
                    hunt_target = None

            if hunt_target and self.bosses is not None:
                danger = self.bosses.compute_mob_danger(
                    str(hunt_target),
                    area=player_state.get("room_area"),
                    room_key=player_state.get("room_key"),
                )
                require_readiness = (
                    danger.is_boss_or_hard
                    or danger.far_stronger
                    or any(m in target_low for m in ("yigos", "gorstal"))
                )
                if require_readiness:
                    rd = self.bosses.check_readiness(
                        str(hunt_target),
                        target_room_key=player_state.get("room_key"),
                    )
                    if not rd["ready"]:
                        failed_c = list(rd.get("failed_checks") or [])
                        goal = rd.get("recommended_goal") or "gear"
                        if "no_healing_available" in failed_c and goal != "gear":
                            if self.supplies is not None:
                                r_plan = self.supplies.needs_restock()
                                if r_plan is not None:
                                    return PlannedTask(
                                        task_type="supplies_restock",
                                        category="equipment",
                                        reason=f"Boss '{hunt_target}' needs healing supplies ({', '.join(r_plan['deficits'].keys())}); restocking",
                                        metadata=r_plan,
                                    )
                            if self.knat_survey is not None and self.knat_survey.needs_survey(player_state):
                                return PlannedTask(
                                    task_type="survey",
                                    category="equipment",
                                    reason=f"Boss '{hunt_target}' needs healing supplies; surveying Knat shops (Nestor/Provisioner)",
                                    target="Knat",
                                    metadata={"action": "knat_survey"},
                                )
                        if goal == "gear" and cat_phase != "learning":
                            return PlannedTask(
                                task_type="equipment",
                                category="equipment",
                                reason=f"Not ready for boss '{hunt_target}' ({'; '.join(rd['reasons'][:2])}); pursuing gear upgrade",
                                target=str(hunt_target),
                                metadata={
                                    "action": "gear_goal",
                                    "blocked_boss": str(hunt_target),
                                    "reasons": rd["reasons"],
                                },
                            )
                        return PlannedTask(
                            task_type="travel",
                            category="hunting",
                            reason=f"Not ready for boss '{hunt_target}' ({'; '.join(rd['reasons'][:2])}); levelling safely instead",
                            target=player_state.get("room_area"),
                            metadata={
                                "action": "levelling_goal",
                                "blocked_boss": str(hunt_target),
                                "reasons": rd["reasons"],
                            },
                        )

        if hunt_target:
            if self.hunting is None:
                short_kw = self._short_target_keyword(str(hunt_target), player_state=player_state, require_article_or_kw=True)
                return PlannedTask(
                    task_type="hunting",
                    category="hunting",
                    reason=f"Hunting target '{hunt_target}'",
                    target=short_kw or str(hunt_target),
                    metadata={"mob_name": str(hunt_target)},
                )
            resolved_hunt = self._plan_resolved_hunt(
                str(hunt_target),
                player_state,
                reason_prefix=f"Hunting target '{hunt_target}'",
                preferred_area=player_state.get("room_area"),
                allow_fallback=True,
                clear_kv_on_unavailable=True,
            )
            if resolved_hunt is not None:
                is_discover = (
                    resolved_hunt.task_type == "travel"
                    and (resolved_hunt.metadata or {}).get("action") == "discover_mob"
                )
                if is_discover and not reward_goal.get("hunt_quest_match"):
                    live_mobs_here = self.hunting._mobs_in_current_room(player_state)
                    has_safe_live_here = any(
                        not self.hunting.is_excluded_mob(
                            mname, player_state, room_key=player_state.get("room_key")
                        )[0]
                        for mname in live_mobs_here
                    )
                    if has_safe_live_here:
                        self.db.set_kv("active_hunt_target", None)
                        self.db.set_kv("active_hunt_keyword", None)
                        resolved_hunt = None
            if resolved_hunt is not None:
                return resolved_hunt

        # Active target selection in current room or routing to rooms with safe mobs
        if self.hunting is not None:
            mobs_here = self.hunting._mobs_in_current_room(player_state)
            safe_ranked: list[tuple[float, int, str, dict[str, Any]]] = []
            for mname in mobs_here:
                excl, _ = self.hunting.is_excluded_mob(
                    mname, player_state, room_key=player_state.get("room_key")
                )
                if excl:
                    continue
                ug_m = self._query_unified(
                    mname,
                    domain="combat_encounter",
                    entity_type="mob",
                    player_state=player_state,
                )
                if ug_m.get("avoid_mob"):
                    continue
                xp_rate = self.hunting.score_mob_xp_per_min(mname, player_state)
                verified_rank = 0 if self._mob_is_consider_verified(mname) else 1
                safe_ranked.append((xp_rate, verified_rank, mname, ug_m))
            if safe_ranked:
                safe_ranked.sort(key=lambda x: (-x[0], x[1], x[2]))
                best_mob = safe_ranked[0][2]
                best_ug = safe_ranked[0][3]
                best_kw = self._short_target_keyword(best_mob, player_state=player_state) or CombatEngine._keyword_from_mob(best_mob)
                return PlannedTask(
                    task_type="hunting",
                    category="hunting",
                    reason=f"Target available in room: '{best_mob}' (xp/min={safe_ranked[0][0]})",
                    target=best_kw,
                    metadata={
                        "action": "pick_and_hunt",
                        "mob_name": best_mob,
                        "knowledge_context": k_ctx,
                        "target_guidance": {
                            "provenance_tier": best_ug.get("provenance_tier"),
                            "immune_actions": best_ug.get("immune_actions", []),
                            "vulnerable_actions": best_ug.get("vulnerable_actions", []),
                            "uncertainty_flags": best_ug.get("uncertainty_flags", []),
                        },
                    },
                )

        favor_state = (
            self.survival.evaluate_favor_hysteresis()
            if hasattr(self.survival, "evaluate_favor_hysteresis")
            else {"needs_favor_recovery": False}
        )
        if favor_state.get("needs_favor_recovery") and self.hunting is not None:
            k_ctx["favor_recovery"] = favor_state
            if hasattr(self.hunting, "find_mob_room_destination"):
                fav_dest = self.hunting.find_mob_room_destination(player_state, prefer_easy=True)
                if fav_dest is not None:
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        reason=(
                            f"Favor recovery ({favor_state.get('rank')} < {favor_state.get('target')}): "
                            f"routing to easy prey {fav_dest['mob_name']} for kill+sac"
                        ),
                        target=str(fav_dest["room_key"]),
                        metadata={"action": "move_to_mob_room", "favor_recovery": favor_state, "dest": fav_dest},
                    )

        if self.hunting is not None:
            dest = self.hunting.find_mob_room_destination(player_state)
            if dest is not None:
                return PlannedTask(
                    task_type="travel",
                    category="hunting",
                    reason=(
                        f"Routing to known mob room '{dest.get('title') or dest['room_key']}' "
                        f"for {dest['mob_name']}"
                    ),
                    target=str(dest["room_key"]),
                    metadata={"action": "move_to_mob_room", "dest": dest},
                )

            if hasattr(self.hunting, "find_best_hunting_zone_or_room"):
                hz = self.hunting.find_best_hunting_zone_or_room(player_state)
                if hz and hz.get("action") == "relocate_zone" and hz.get("area"):
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        reason=f"Graduating to Lv{level}-matched safe hunting zone '{hz['area']}'",
                        target=str(hz["area"]),
                        metadata={
                            "action": "relocate_zone",
                            "from_area": player_state.get("room_area"),
                            "to_area": hz["area"],
                            "path": hz.get("path", []),
                        },
                    )

        # Below max mortal level: when no safe hunt target is known yet,
        # explore verified unmapped safe exits BEFORE general sweeps / mastery sweeps.
        if (
            not favor_state.get("needs_favor_recovery")
            and level < max_mortal
            and self._has_reachable_safe_unexplored_exit(player_state)
        ):
            explore_meta: dict[str, Any] = {"action": "explore"}
            if gear_data_gate_skipped:
                explore_meta["data_gate_reason"] = "skipped: no item data"
            return PlannedTask(
                task_type="travel",
                category="hunting",
                reason="Exploring verified unmapped safe exits to find safe hunt targets",
                metadata=explore_meta,
            )

        if self.catalogue is not None and hasattr(self.catalogue, "get_lowest_coverage_areas"):
            sweep_areas = self.catalogue.get_lowest_coverage_areas(
                level=player_state.get("level"),
                exclude_danger=True,
                limit=3,
            )
            if sweep_areas:
                best_area = sweep_areas[0]
                return PlannedTask(
                    task_type="travel",
                    category="hunting",
                    reason=f"Sweeping lowest-coverage safe area '{best_area['area']}' ({best_area['kills_logged']} kills)",
                    target=str(best_area["area"]),
                    metadata={
                        "action": "sweep_low_coverage",
                        "area": best_area["area"],
                        "kills_logged": best_area["kills_logged"],
                        "items_known": best_area["items_known"],
                    },
                )

        if self.area_readiness is not None and player_state.get("room_area"):
            cur_rep = self.area_readiness.evaluate_area_for_mapping(str(player_state["room_area"]))
            if not cur_rep.ready:
                if (
                    cur_rep.recommended_action == "gear_up"
                    and not gear_data_gate_skipped
                    and cat_phase != "learning"
                ):
                    return PlannedTask(
                        task_type="equipment",
                        category="equipment",
                        reason=f"Area '{cur_rep.area_name}' gear gate: {', '.join(cur_rep.reasons[:2])}",
                        metadata={"action": "gear_goal", "area_readiness": cur_rep.reasons},
                    )
                frontier = self.area_readiness.pick_next_area_frontier(player_state.get("room_key"))
                if frontier is not None and frontier.get("area"):
                    return PlannedTask(
                        task_type="travel",
                        category="hunting",
                        reason=f"Routing to ready frontier in '{frontier['area']}'",
                        target=str(frontier["area"]),
                        metadata={
                            "action": "relocate_zone",
                            "from_area": player_state.get("room_area"),
                            "to_area": frontier["area"],
                            "path": frontier.get("path", []),
                        },
                    )

        if self.mastery is not None:
            m_task = self.mastery.choose_next_completionist_task(player_state)
            if m_task is not None:
                return self._wrap_mastery_task(m_task)

        fallback_meta: dict[str, Any] = {"action": "explore"}
        if gear_data_gate_skipped:
            fallback_meta["data_gate_reason"] = "skipped: no item data"
        return PlannedTask(
            task_type="travel",
            category="hunting",
            reason="Exploring verified exits to map rooms & find safe targets",
            metadata=fallback_meta,
        )

    def _plan_resolved_hunt(
        self,
        target_mob: str,
        player_state: dict[str, Any],
        *,
        reason_prefix: str,
        preferred_area: Optional[str] = None,
        extra_meta: Optional[dict[str, Any]] = None,
        allow_fallback: bool = True,
        clear_kv_on_unavailable: bool = False,
    ) -> Optional[PlannedTask]:
        meta_base = dict(extra_meta or {})
        if self.hunting is None:
            short_kw = self._short_target_keyword(
                str(target_mob), player_state=player_state, require_article_or_kw=True
            )
            return PlannedTask(
                task_type="hunting",
                category="hunting",
                reason=reason_prefix,
                target=short_kw or str(target_mob),
                metadata={"mob_name": str(target_mob), **meta_base},
            )

        acq = self.hunting.plan_target_acquisition(
            str(target_mob),
            player_state,
            preferred_area=preferred_area,
        )
        act = acq.get("action")
        if act == "in_room":
            matched_mob = str(acq.get("mob_name") or target_mob)
            kw = str(
                acq.get("keyword")
                or self._short_target_keyword(matched_mob, player_state=player_state, require_article_or_kw=True)
                or CombatEngine._keyword_from_mob(matched_mob)
            )
            return PlannedTask(
                task_type="hunting",
                category="hunting",
                reason=f"{reason_prefix} (verified in room: '{matched_mob}')",
                target=kw,
                metadata={"action": "hunt_target", "mob_name": matched_mob, **meta_base},
            )
        if act == "move_to_mob_room":
            return PlannedTask(
                task_type="travel",
                category="hunting",
                reason=(
                    f"{reason_prefix} -> routing to known spawn '{acq.get('title') or acq['room_key']}' "
                    f"({acq.get('area') or 'Unknown'}, {acq.get('steps', 0)} steps)"
                ),
                target=str(acq["room_key"]),
                metadata={
                    "action": "move_to_mob_room",
                    "dest": acq,
                    "target_mob": str(target_mob),
                    **meta_base,
                },
            )
        if act == "discover_mob":
            return PlannedTask(
                task_type="travel",
                category="hunting",
                reason=(
                    f"{reason_prefix} -> discovering '{target_mob}' via {acq.get('discovery_mode', 'frontier')} "
                    f"at '{acq.get('title') or acq.get('room_key') or acq.get('area')}'"
                ),
                target=str(acq.get("room_key") or acq.get("area") or ""),
                metadata={
                    "action": "discover_mob",
                    "dest": acq,
                    "target_mob": str(target_mob),
                    **meta_base,
                },
            )
        if act == "wait_respawn" and not allow_fallback:
            return PlannedTask(
                task_type="idle",
                category="hunting",
                reason=f"{reason_prefix} -> waiting for respawn ({acq.get('reason')})",
                target=str(acq.get("room_key") or target_mob),
                metadata={"action": "wait_respawn", "acq": acq, "target_mob": str(target_mob), **meta_base},
            )
        if clear_kv_on_unavailable:
            cur_kv = self.db.get_kv("active_hunt_target")
            if cur_kv and str(cur_kv).strip().lower() == str(target_mob).strip().lower():
                self.db.set_kv("active_hunt_target", None)
                self.db.set_kv("active_hunt_keyword", None)
        return None

    def _short_target_keyword(
        self,
        raw_target: Optional[str] = None,
        *,
        player_state: Optional[dict[str, Any]] = None,
        require_article_or_kw: bool = False,
    ) -> Optional[str]:
        """Resolve short combat keyword (combat.active_fight.target_keyword / active_hunt_keyword), never full article-prefixed name or 'mob'."""
        af = getattr(self.combat, "active_fight", None)
        if raw_target is None and af is not None:
            af_kw = str(getattr(af, "target_keyword", "") or "").strip()
            if af_kw and af_kw.lower() != "mob":
                return CombatEngine._keyword_from_mob(af_kw) if " " in af_kw else af_kw
            af_name = str(getattr(af, "mob_name", "") or "").strip()
            if af_name and af_name.lower() != "mob":
                kw = CombatEngine._keyword_from_mob(af_name)
                if kw and kw.lower() != "mob":
                    return kw

        hunt_kw = str(self.db.get_kv("active_hunt_keyword") or "").strip()
        hunt_full = str(self.db.get_kv("active_hunt_target") or "").strip()
        if raw_target is not None:
            raw_clean = str(raw_target).strip()
            if raw_clean and raw_clean.lower() != "mob":
                if (
                    hunt_kw
                    and hunt_kw.lower() != "mob"
                    and (
                        raw_clean.lower() == hunt_full.lower()
                        or hunt_kw.lower() in raw_clean.lower().split()
                    )
                ):
                    return CombatEngine._keyword_from_mob(hunt_kw) if " " in hunt_kw else hunt_kw
                first_tok = raw_clean.lower().split()[0]
                if require_article_or_kw and first_tok not in {"a", "an", "the", "some"}:
                    return raw_clean
                kw = CombatEngine._keyword_from_mob(raw_clean)
                if kw and kw.lower() != "mob":
                    return kw

        if hunt_kw and hunt_kw.lower() != "mob":
            return CombatEngine._keyword_from_mob(hunt_kw) if " " in hunt_kw else hunt_kw
        if hunt_full and hunt_full.lower() != "mob":
            kw = CombatEngine._keyword_from_mob(hunt_full)
            if kw and kw.lower() != "mob":
                return kw

        if player_state and player_state.get("room_key"):
            room = self.db.get_room(str(player_state["room_key"]))
            if room:
                import json as _json
                try:
                    mobs_seen = _json.loads(room.get("mobs_seen_json") or "[]")
                except Exception:
                    mobs_seen = []
                if isinstance(mobs_seen, list) and mobs_seen:
                    kw = CombatEngine._keyword_from_mob(str(mobs_seen[0]))
                    if kw and kw.lower() != "mob":
                        return kw
        return None

