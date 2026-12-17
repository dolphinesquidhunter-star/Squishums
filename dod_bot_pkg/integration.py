"""Central System-Wide Integration Hub & Event Bus for Dawn of Demise Bot.

Python 3.10+ stdlib only.

Connects all authoritative subsystems (`BotBrain`, `BotOrchestrator`, `TaskPlanner`,
`ActivePlaySupervisor`, `MasteryCoordinator`, `SurvivalPlanner`, `CombatEngine`,
`SkillsManager`, `EquipmentManager`, `SuppliesManager`, `BossEngine`, `BloodManager`,
`QuestManager`, `HuntingManager`, `AreaReadinessManager`, `AreaLadderManager`,
`KnatSurveyManager`, `BootstrapManager`, `WorldMapper`, `MasterCrawler`,
`CatalogueManager`, `LearningEngine`, `RunAnalyzer`, `SelfImprover`,
`LessonFixEngine`, `KnowledgeManager`, `WorldIntelligenceEngine`,
`LiveIntelligenceEngine`, `LoginManager`, `PromptManager`, `BotDatabase`,
`CommandGate`) through typed, character-epoch-scoped events without introducing
duplicate decision loops or bypassing `CommandGate` / Mudlet bridge authority.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger("dod_integration")

INTEGRATION_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "state_updated",
        "prompt_parsed",
        "level_up",
        "room_changed",
        "combat_started",
        "combat_event",
        "fight_finished",
        "death",
        "skill_unlocked",
        "practice_synced",
        "equipment_changed",
        "inventory_changed",
        "quest_updated",
        "discovery_updated",
        "lesson_recorded",
        "action_failed",
        "task_completed",
        "session_changed",
        "disconnected",
        "reconnected",
        "botstop",
    }
)

EventCallback = Callable[["IntegrationEvent"], None]


@dataclass
class IntegrationEvent:
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    source: str = "system"
    char_key: str = ""
    session_epoch: int = 0
    ts: float = 0.0


class BotIntegrationHub:
    """Authoritative synchronous event hub and state-propagation coordinator."""

    def __init__(
        self,
        brain: Any,
        *,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.brain = brain
        self._clock = clock or getattr(brain, "_clock", None) or time.monotonic
        self._subscribers: dict[str, list[tuple[str, EventCallback]]] = {}
        self._wildcard_subscribers: list[tuple[str, EventCallback]] = []
        self._history: deque[dict[str, Any]] = deque(maxlen=250)
        self._counts: dict[str, int] = {}
        self._session_epoch: int = 1
        self._dispatch_depth: int = 0
        self._max_dispatch_depth: int = 6
        self._last_room_key: Optional[str] = None
        self._last_level: Optional[int] = None
        self._last_area: Optional[str] = None
        self._registered_defaults: bool = False

        self.attach_subsystems()
        self.register_default_subscribers()

    def _current_char_key(self) -> str:
        db = getattr(self.brain, "db", None)
        if db is None:
            return ""
        try:
            st = db.get_character_state()
            name = str(st.get("char_name") or "").strip().lower()
            if name:
                return name
        except Exception:
            pass
        sess = getattr(self.brain, "session", None)
        if sess is not None and getattr(sess, "profile", None) is not None:
            return str(getattr(sess.profile, "name", "") or "").strip().lower()
        return ""

    def attach_subsystems(self) -> list[str]:
        """Bind back-references to this hub on every existing subsystem cleanly."""
        attached: list[str] = []
        attr_names = (
            "gate",
            "orchestrator",
            "planner",
            "supervisor",
            "mastery",
            "survival",
            "combat",
            "skills",
            "equipment",
            "supplies",
            "bosses",
            "blood",
            "quests",
            "hunting",
            "area_readiness",
            "ladder",
            "knat_survey",
            "bootstrap",
            "mapper",
            "crawler",
            "catalogue",
            "learning",
            "run_analyzer",
            "self_improver",
            "lesson_engine",
            "knowledge",
            "world_intel",
            "live_intel",
            "login",
            "prompt_manager",
        )
        for attr in attr_names:
            obj = getattr(self.brain, attr, None)
            if obj is None:
                continue
            try:
                setattr(obj, "integration", self)
                attached.append(attr)
            except Exception:
                pass
        return attached

    def subscribe(
        self,
        event_type: str,
        callback: EventCallback,
        *,
        name: Optional[str] = None,
    ) -> None:
        sub_name = name or getattr(callback, "__name__", "subscriber")
        if event_type == "*":
            if not any(n == sub_name and cb is callback for n, cb in self._wildcard_subscribers):
                self._wildcard_subscribers.append((sub_name, callback))
            return
        bucket = self._subscribers.setdefault(event_type, [])
        if not any(n == sub_name and cb is callback for n, cb in bucket):
            bucket.append((sub_name, callback))

    def emit(
        self,
        event_type: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        source: str = "system",
    ) -> IntegrationEvent:
        """Publish an event to typed & wildcard subscribers with loop/error isolation."""
        if event_type not in INTEGRATION_EVENT_TYPES:
            logger.debug("Emitting custom integration event type: %s", event_type)
        evt = IntegrationEvent(
            event_type=event_type,
            payload=dict(payload or {}),
            source=source,
            char_key=self._current_char_key(),
            session_epoch=self._session_epoch,
            ts=float(self._clock()),
        )
        self._counts[event_type] = self._counts.get(event_type, 0) + 1
        self._history.append(
            {
                "event_type": event_type,
                "source": source,
                "char_key": evt.char_key,
                "session_epoch": evt.session_epoch,
                "ts": evt.ts,
                "payload_keys": sorted(evt.payload.keys()),
                "payload": dict(evt.payload),
            }
        )

        if self._dispatch_depth >= self._max_dispatch_depth:
            logger.debug(
                "Suppressed recursive integration event %s at depth %d",
                event_type,
                self._dispatch_depth,
            )
            return evt

        self._dispatch_depth += 1
        try:
            for sub_name, cb in list(self._subscribers.get(event_type, [])):
                try:
                    cb(evt)
                except Exception as exc:
                    logger.debug("Integration subscriber %s (%s) error: %s", sub_name, event_type, exc)
            for sub_name, cb in list(self._wildcard_subscribers):
                try:
                    cb(evt)
                except Exception as exc:
                    logger.debug("Integration wildcard %s (%s) error: %s", sub_name, event_type, exc)
        finally:
            self._dispatch_depth = max(0, self._dispatch_depth - 1)
        return evt

    def register_default_subscribers(self) -> None:
        if self._registered_defaults:
            return
        self._registered_defaults = True

        self.subscribe("level_up", self._on_level_up, name="hub:level_up")
        self.subscribe("prompt_parsed", self._on_prompt_parsed, name="hub:prompt_parsed")
        self.subscribe("room_changed", self._on_room_changed, name="hub:room_changed")
        self.subscribe("fight_finished", self._on_fight_finished, name="hub:fight_finished")
        self.subscribe("death", self._on_death, name="hub:death")
        self.subscribe("skill_unlocked", self._on_skill_or_practice, name="hub:skill_unlocked")
        self.subscribe("practice_synced", self._on_skill_or_practice, name="hub:practice_synced")
        self.subscribe("equipment_changed", self._on_gear_or_inv_changed, name="hub:equipment_changed")
        self.subscribe("inventory_changed", self._on_gear_or_inv_changed, name="hub:inventory_changed")
        self.subscribe("quest_updated", self._on_quest_updated, name="hub:quest_updated")
        self.subscribe("discovery_updated", self._on_discovery_updated, name="hub:discovery_updated")
        self.subscribe("lesson_recorded", self._on_lesson_recorded, name="hub:lesson_recorded")
        self.subscribe("action_failed", self._on_action_failed, name="hub:action_failed")
        self.subscribe("task_completed", self._on_task_completed, name="hub:task_completed")
        self.subscribe("session_changed", self._on_session_changed, name="hub:session_changed")
        self.subscribe("disconnected", self._on_disconnected, name="hub:disconnected")
        self.subscribe("reconnected", self._on_reconnected, name="hub:reconnected")
        self.subscribe("botstop", self._on_botstop, name="hub:botstop")

    # ------------------------------------------------------------------
    # Subsystem Synchronization Handlers
    # ------------------------------------------------------------------
    def _on_prompt_parsed(self, evt: IntegrationEvent) -> None:
        db = getattr(self.brain, "db", None)
        if db is None:
            return
        st = db.get_character_state()
        cur_rk = st.get("room_key")
        cur_area = st.get("room_area")
        cur_lvl = st.get("level")

        if self._last_level is not None and cur_lvl is not None and int(cur_lvl) > int(self._last_level):
            prev_lvl = int(self._last_level)
            self._last_level = int(cur_lvl)
            self.emit(
                "level_up",
                {"new_level": int(cur_lvl), "previous_level": prev_lvl, "via": "prompt_diff"},
                source="prompt_parsed",
            )
        elif cur_lvl is not None:
            self._last_level = int(cur_lvl)

        if cur_rk and cur_rk != self._last_room_key:
            prev_rk = self._last_room_key
            prev_area = self._last_area
            self._last_room_key = str(cur_rk)
            self._last_area = str(cur_area or "") if cur_area else None
            if prev_rk is not None:
                self.emit(
                    "room_changed",
                    {
                        "from_room_key": prev_rk,
                        "to_room_key": str(cur_rk),
                        "from_area": prev_area,
                        "to_area": cur_area,
                        "room_vnum": st.get("room_vnum"),
                    },
                    source="prompt_parsed",
                )
        elif cur_area and cur_area != self._last_area:
            self._last_area = str(cur_area)

    def _on_room_changed(self, evt: IntegrationEvent) -> None:
        to_rk = evt.payload.get("to_room_key")
        to_area = evt.payload.get("to_area")
        from_area = evt.payload.get("from_area")
        db = getattr(self.brain, "db", None)
        hunting = getattr(self.brain, "hunting", None)
        if hunting is not None and from_area and to_area and str(from_area).lower() != str(to_area).lower():
            # Area changed: force fresh `where` snapshot if queried later
            hunting._last_where_snapshot = None

        sup = getattr(self.brain, "supervisor", None)
        if sup is not None and db is not None:
            try:
                sup.update_progress_meter(db.get_character_state())
            except Exception:
                pass

        # Re-evaluate recovery/block status when room changes out of blocked area
        if sup is not None and getattr(sup, "mode", None) == "BLOCKED" and to_area:
            blk_area = str(getattr(sup, "_blocked_area", "") or "").strip().lower()
            if blk_area and str(to_area).strip().lower() != blk_area:
                sup.mode = "ACTIVE"
                sup._blocked_area = ""
                sup.blocked_reason = ""

        # Check quest room arrivals if quest manager exposes progress helpers
        quests = getattr(self.brain, "quests", None)
        if quests is not None and to_rk and hasattr(quests, "on_room_entered"):
            try:
                quests.on_room_entered(str(to_rk), area=to_area)
            except Exception:
                pass

    def _on_level_up(self, evt: IntegrationEvent) -> None:
        db = getattr(self.brain, "db", None)
        if db is None:
            return
        st = db.get_character_state()
        new_lvl = int(evt.payload.get("new_level") or st.get("level") or 1)
        self._last_level = new_lvl
        cls_name = st.get("class_name")
        char_name = st.get("char_name") or "Player"

        # 1. Clear stale skill/stat training backoffs & deferrals so new level skills unlock cleanly
        skills = getattr(self.brain, "skills", None)
        if skills is not None:
            try:
                skills._skill_training_backoff_until = 0.0
                skills._train_stats_backoff_until = 0.0
            except Exception:
                pass
            if char_name and cls_name:
                try:
                    db.conn.execute(
                        "UPDATE character_skills SET deferred_until_utc = NULL WHERE LOWER(char_name) = LOWER(?) AND LOWER(class_name) = LOWER(?)",
                        (char_name, cls_name),
                    )
                    db.conn.commit()
                except Exception:
                    pass
            try:
                unlocked_now = skills.get_unlocked_skills_for_character(
                    class_name=cls_name, level=new_lvl, char_name=char_name
                )
                skills.build_combat_rotation(class_name=cls_name)
                if unlocked_now:
                    self.emit(
                        "skill_unlocked",
                        {"level": new_lvl, "unlocked_count": len(unlocked_now), "skills": [s["name"] for s in unlocked_now[:12]]},
                        source="level_up",
                    )
            except Exception:
                pass

        # 2. Clear flee avoids & outleveled blockers in HuntingManager
        hunting = getattr(self.brain, "hunting", None)
        if hunting is not None and hasattr(hunting, "recheck_outleveled_targets"):
            try:
                hunting.recheck_outleveled_targets(new_lvl)
            except Exception:
                pass

        # 3. Re-evaluate equipment want-list & flag loadout refresh
        db.set_kv("loadout_reeval_needed", True)
        equipment = getattr(self.brain, "equipment", None)
        if equipment is not None:
            try:
                if hasattr(equipment, "has_sufficient_item_data") and equipment.has_sufficient_item_data():
                    equipment.refresh_want_list()
            except Exception:
                pass

        # 4. Clear unreachable zone & boss readiness cooldowns before area re-evaluation
        gate = getattr(self.brain, "gate", None)
        if gate is not None and hasattr(gate, "_cooldowns"):
            try:
                for k in list(gate._cooldowns.keys()):
                    if k.startswith("planner:unreachable_zone:") or k.startswith("skills:"):
                        gate._cooldowns.pop(k, None)
            except Exception:
                pass

        # 5. Re-evaluate AreaLadderManager & AreaReadiness
        ladder = getattr(self.brain, "ladder", None)
        learning = getattr(self.brain, "learning", None)
        area_readiness = getattr(self.brain, "area_readiness", None)
        if ladder is not None:
            try:
                rec = ladder.evaluate_area_progression(
                    st,
                    learning=learning,
                    area_readiness=area_readiness,
                )
                if rec.get("recommended_area"):
                    db.set_kv("recommended_hunting_area", rec["recommended_area"])
            except Exception:
                pass

        # 6. Update BossEngine / MasteryCoordinator snapshot / Survival sleep fever clear
        survival = getattr(self.brain, "survival", None)
        if survival is not None and hasattr(survival, "clear_sleep_fever_block"):
            try:
                survival.clear_sleep_fever_block()
            except Exception:
                pass
        mastery = getattr(self.brain, "mastery", None)
        if mastery is not None and hasattr(mastery, "record_snapshot"):
            try:
                mastery.record_snapshot()
            except Exception:
                pass

        orch = getattr(self.brain, "orchestrator", None)
        if orch is not None:
            orch._last_no_task_warn_key = None

    def _on_skill_or_practice(self, evt: IntegrationEvent) -> None:
        skills = getattr(self.brain, "skills", None)
        equipment = getattr(self.brain, "equipment", None)
        db = getattr(self.brain, "db", None)
        cls_name = db.get_character_state().get("class_name") if db is not None else None
        if skills is not None:
            try:
                skills.build_combat_rotation(class_name=cls_name)
            except Exception:
                pass
        sup = getattr(self.brain, "supervisor", None)
        if sup is not None and evt.event_type == "practice_synced":
            # Practice sync may have unlocked identify/combat spells; clear training/gear blacklists cleanly
            try:
                for blk in list(getattr(sup, "_task_blacklist", {}).keys()):
                    if blk.startswith(("training", "gear", "quest")):
                        sup._task_blacklist.pop(blk, None)
            except Exception:
                pass
        if equipment is not None and evt.event_type in ("skill_unlocked", "practice_synced"):
            try:
                if hasattr(equipment, "has_sufficient_item_data") and equipment.has_sufficient_item_data():
                    equipment.refresh_want_list()
            except Exception:
                pass

    def _on_fight_finished(self, evt: IntegrationEvent) -> None:
        summary = evt.payload
        mob_name = str(summary.get("mob_name") or "").strip()
        result = str(summary.get("result") or "").strip().lower()
        xp_gained = int(summary.get("xp_gained") or 0)
        db = getattr(self.brain, "db", None)
        st = db.get_character_state() if db is not None else {}

        hunting = getattr(self.brain, "hunting", None)
        if hunting is not None and mob_name:
            if result == "victory":
                try:
                    if hasattr(hunting, "record_kill_in_ring"):
                        hunting.record_kill_in_ring(
                            mob_name,
                            level=st.get("level"),
                            xp_gained=xp_gained,
                        )
                except Exception:
                    pass
                # Record spawn state as absent_or_killed in current room if known
                cur_rk = st.get("room_key")
                if cur_rk and db is not None and hasattr(db, "record_mob_absent_or_killed"):
                    try:
                        db.record_mob_absent_or_killed(
                            mob_name,
                            str(cur_rk),
                            reason="killed",
                            area=st.get("room_area"),
                        )
                    except Exception:
                        pass
            elif result in ("fled", "death"):
                # Clear active_hunt_target if we had to flee or died against it
                if db is not None:
                    cur_ht = str(db.get_kv("active_hunt_target") or "").strip().lower()
                    if cur_ht and (cur_ht == mob_name.lower() or cur_ht in mob_name.lower()):
                        db.set_kv("active_hunt_target", None)
                        db.set_kv("active_hunt_keyword", None)

        quests = getattr(self.brain, "quests", None)
        if quests is not None and result == "victory" and mob_name:
            if hasattr(quests, "on_mob_killed"):
                try:
                    quests.on_mob_killed(mob_name)
                except Exception:
                    pass

        area_readiness = getattr(self.brain, "area_readiness", None)
        if area_readiness is not None and result in ("fled", "death"):
            area_nm = st.get("room_area")
            if area_nm and hasattr(area_readiness, "auto_avoid_area_if_needed"):
                try:
                    area_readiness.auto_avoid_area_if_needed(
                        str(area_nm),
                        reason=f"{result}:{mob_name}",
                        deaths_increment=(1 if result == "death" else 0),
                    )
                except Exception:
                    pass

        mastery = getattr(self.brain, "mastery", None)
        if mastery is not None and hasattr(mastery, "record_snapshot") and result == "victory":
            try:
                mastery.record_snapshot()
            except Exception:
                pass

    def _on_death(self, evt: IntegrationEvent) -> None:
        db = getattr(self.brain, "db", None)
        st = db.get_character_state() if db is not None else {}
        if db is not None:
            db.set_kv("active_hunt_target", None)
            db.set_kv("active_hunt_keyword", None)
            db.set_kv("active_buffs", [])
            db.set_kv("active_debuffs", [])
        survival = getattr(self.brain, "survival", None)
        if survival is not None and hasattr(survival, "clear_sleep_fever_block"):
            try:
                survival.clear_sleep_fever_block()
            except Exception:
                pass
        sup = getattr(self.brain, "supervisor", None)
        if sup is not None:
            try:
                sup.reset_recovery()
                sup.record_decision(
                    mode=sup.mode,
                    activity="recovering",
                    reason=f"death:{evt.payload.get('reason') or st.get('room_key') or 'killed'}",
                )
            except Exception:
                pass

    def _on_gear_or_inv_changed(self, evt: IntegrationEvent) -> None:
        db = getattr(self.brain, "db", None)
        equipment = getattr(self.brain, "equipment", None)
        skills = getattr(self.brain, "skills", None)
        supplies = getattr(self.brain, "supplies", None)
        if db is not None:
            db.set_kv("loadout_reeval_needed", True)
        if equipment is not None:
            try:
                if hasattr(equipment, "has_sufficient_item_data") and equipment.has_sufficient_item_data():
                    equipment.refresh_want_list()
            except Exception:
                pass
        if evt.event_type == "equipment_changed" and skills is not None:
            try:
                cls_name = db.get_character_state().get("class_name") if db is not None else None
                skills.build_combat_rotation(class_name=cls_name)
            except Exception:
                pass
        if supplies is not None and hasattr(supplies, "invalidate_cache"):
            try:
                supplies.invalidate_cache()
            except Exception:
                pass

    def _on_quest_updated(self, evt: IntegrationEvent) -> None:
        mastery = getattr(self.brain, "mastery", None)
        if mastery is not None and hasattr(mastery, "record_snapshot"):
            try:
                mastery.record_snapshot()
            except Exception:
                pass
        db = getattr(self.brain, "db", None)
        if db is not None and evt.payload.get("completed"):
            db.set_kv("loadout_reeval_needed", True)
        equipment = getattr(self.brain, "equipment", None)
        if equipment is not None:
            try:
                if hasattr(equipment, "has_sufficient_item_data") and equipment.has_sufficient_item_data():
                    equipment.refresh_want_list()
            except Exception:
                pass

    def _on_discovery_updated(self, evt: IntegrationEvent) -> None:
        """Propagate newly extracted help claims, discovery facts, contradictions, and intel downstream."""
        db = getattr(self.brain, "db", None)
        skills = getattr(self.brain, "skills", None)
        self_improver = getattr(self.brain, "self_improver", None)
        survival = getattr(self.brain, "survival", None)
        equipment = getattr(self.brain, "equipment", None)

        if self_improver is not None and hasattr(self_improver, "recheck_blocked_goals"):
            try:
                self_improver.recheck_blocked_goals()
            except Exception:
                pass
        if survival is not None and hasattr(survival, "learn_regen_rooms_from_help"):
            try:
                survival.learn_regen_rooms_from_help()
            except Exception:
                pass
        if skills is not None and db is not None:
            try:
                cls_name = db.get_character_state().get("class_name")
                skills.build_combat_rotation(class_name=cls_name)
            except Exception:
                pass
        if equipment is not None:
            try:
                if hasattr(equipment, "has_sufficient_item_data") and equipment.has_sufficient_item_data():
                    equipment.refresh_want_list()
            except Exception:
                pass

    def _on_lesson_recorded(self, evt: IntegrationEvent) -> None:
        # Clear any stale planner/hunt locks if a fix action just updated active hunt or blocked exits
        fix_act = str(evt.payload.get("fix_action") or "").strip().lower()
        if fix_act == "rescan_room_and_pick_another_target":
            db = getattr(self.brain, "db", None)
            if db is not None:
                db.set_kv("active_hunt_target", None)
                db.set_kv("active_hunt_keyword", None)

    def _on_action_failed(self, evt: IntegrationEvent) -> None:
        """Handle failure cleanly across Gate, LessonFixEngine, Supervisor without infinite loops."""
        task_key = str(evt.payload.get("task_key") or evt.payload.get("action") or "action").strip()
        reason = str(evt.payload.get("reason") or "failed").strip()
        gate = getattr(self.brain, "gate", None)
        sup = getattr(self.brain, "supervisor", None)
        db = getattr(self.brain, "db", None)
        st = db.get_character_state() if db is not None else {}

        if gate is not None and hasattr(gate, "record_failure"):
            try:
                gate.record_failure(task_key, reason, cooldown_key=f"integration:fail:{task_key}")
            except Exception:
                pass
        if sup is not None:
            try:
                sup.record_goal_failure(task_key)
                if getattr(sup, "lessons", None) is not None:
                    ctx_k = sup.lessons.build_context_key(
                        task_type=str(evt.payload.get("task_type") or "action"),
                        player_state=st,
                        room_or_step=str(st.get("room_key") or ""),
                    )
                    sup.lessons.record_outcome(ctx_k, task_key, reason, success=False)
                    if evt.payload.get("failure_text"):
                        sup.lessons.apply_fix(
                            str(evt.payload["failure_text"]),
                            context={
                                "room_key": st.get("room_key"),
                                "direction": evt.payload.get("direction"),
                                "target": evt.payload.get("target"),
                            },
                        )
            except Exception:
                pass

    def _on_task_completed(self, evt: IntegrationEvent) -> None:
        run_analyzer = getattr(self.brain, "run_analyzer", None)
        self_improver = getattr(self.brain, "self_improver", None)
        task_type = str(evt.payload.get("task") or "")
        area = evt.payload.get("area")
        target = evt.payload.get("target")
        if run_analyzer is not None and getattr(run_analyzer, "active_run_id", None) is not None:
            # Allow RunAnalyzer to retain current run or annotate milestone without interrupting combat
            pass
        if self_improver is not None and task_type in ("hunting", "quest", "gear_run") and hasattr(self_improver, "review_and_refine"):
            if evt.payload.get("outcome_status") in ("blocked", "failed"):
                try:
                    self_improver.review_and_refine(current_area=area, target_mob=target)
                except Exception:
                    pass

    def _on_session_changed(self, evt: IntegrationEvent) -> None:
        self._session_epoch += 1
        db = getattr(self.brain, "db", None)
        st = db.get_character_state() if db is not None else {}
        self._last_room_key = st.get("room_key")
        self._last_area = st.get("room_area")
        self._last_level = int(st["level"]) if st.get("level") is not None else None

    def _on_disconnected(self, evt: IntegrationEvent) -> None:
        combat = getattr(self.brain, "combat", None)
        if combat is not None and getattr(combat, "active_fight", None) is not None:
            try:
                combat.finalize_interrupted(f"disconnect:{evt.payload.get('reason') or 'lost'}")
            except Exception:
                pass
        orch = getattr(self.brain, "orchestrator", None)
        if orch is not None and getattr(orch, "running", False):
            try:
                orch.stop(f"disconnect:{evt.payload.get('reason') or 'lost'}", kill_switch=False)
            except Exception:
                pass
        sup = getattr(self.brain, "supervisor", None)
        if sup is not None:
            try:
                sup.reset_recovery()
            except Exception:
                pass

    def _on_reconnected(self, evt: IntegrationEvent) -> None:
        orch = getattr(self.brain, "orchestrator", None)
        if orch is not None:
            orch._last_no_task_warn_key = None
            orch._last_discovery_sig = None

    def _on_botstop(self, evt: IntegrationEvent) -> None:
        sup = getattr(self.brain, "supervisor", None)
        if sup is not None:
            try:
                sup.reset_recovery()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Audit & Inspection Helpers
    # ------------------------------------------------------------------
    def get_summary(self) -> dict[str, Any]:
        return {
            "session_epoch": self._session_epoch,
            "char_key": self._current_char_key(),
            "event_counts": dict(self._counts),
            "total_events": sum(self._counts.values()),
            "recent_events": list(self._history)[-20:],
        }

    def get_recent_events(
        self, event_type: Optional[str] = None, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        rows = list(self._history)
        if event_type:
            rows = [r for r in rows if r["event_type"] == event_type]
        return rows[-max(1, int(limit)) :]
