"""Autonomous Dawn of Demise research character optimizer & creation workflow.

Uses ONLY documented and live-verified `tdod.org:4000` character creation menus,
stat roll prompts, `BotBrain`, `LoginManager`, `PromptManager`, `CommandGate`, and
gitignored local credential storage (`dod_local_credentials.json`).

Security & safety guarantees:
- Passwords are generated via `secrets`, stored ONLY in gitignored local credentials,
  and NEVER written to SQLite, `dod_profiles.json`, or logs.
- Preserves all existing profiles (such as `loriska`) and prior research records.
- Honors Phase 2 Mudlet-only lockout and `#botstop` (`kill_switch_active`).
- Checkpoints every creation transition in SQLite (`research_character_creations`)
  so interrupted runs can recover without creating duplicate characters.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from dod_bot_pkg.command_gate import FailedActionError
from dod_bot_pkg.config import (
    ActiveCharacterSession,
    CharacterCredentials,
    CharacterProfile,
    INELIGIBLE_REMORT_CLASSES,
    KNOWN_CLASSES,
    is_placeholder_profile,
    load_active_character_session,
    load_profiles,
    load_research_character_session,
    resolve_mud_connection_config,
    save_research_profile_and_credentials,
    scrub_log_text,
)
from dod_bot_pkg.db import BotDatabase
from dod_bot_pkg.dev_research import ResearchTransportDisabledError
from dod_bot_pkg.login import (
    FADING_WORLD_RE,
    HILOREX_NEW_CHAR_RE,
    LoginState,
    NAME_PROMPT_RE,
    PASSWORD_PROMPT_RE,
    PRESS_ENTER_RE,
)
from dod_bot_pkg.parser import strip_ansi
from dod_bot_pkg.skills import CLASS_TRAIN_PRIORITY
from dod_bot_pkg.telnet_client import TelnetLineClient

logger = logging.getLogger("dod_char_creation")

STANDARD_RACES: tuple[str, ...] = (
    "Human",
    "Elf",
    "Dwarf",
    "Halfling",
    "Pixie",
    "Half-Ogre",
    "Half-Orc",
    "Half-Troll",
    "Half-Elf",
    "Gith",
    "Drow",
    "Sea-Elf",
    "Lizardman",
    "Gnome",
)

# Live-verified class -> legal race options on tdod.org:4000
CLASS_LEGAL_RACES: dict[str, tuple[str, ...]] = {
    "Angel": ("Eladrin", "Aasimon"),
    "Assassin": ("Human", "Elf", "Dwarf", "Halfling", "Half-Elf", "Gith", "Drow", "Sea-Elf", "Gnome"),
    "Augurer": ("Human", "Elf", "Dwarf", "Halfling", "Half-Elf", "Gith", "Drow", "Sea-Elf", "Gnome"),
    "Cleric": STANDARD_RACES,
    "Demon": ("Baatezu", "Tanarri"),
    "Druid": ("Human", "Pixie", "Half-Elf"),
    "Mage": STANDARD_RACES,
    "Paladin": ("Human",),
    "Psionicist": ("Human", "Elf", "Dwarf", "Halfling", "Half-Elf", "Gith", "Drow", "Gnome"),
    "Ranger": ("Human", "Elf", "Half-Elf", "Gith", "Drow", "Sea-Elf"),
    "Thief": STANDARD_RACES,
    "Vampire": (
        "Human",
        "Elf",
        "Dwarf",
        "Halfling",
        "Half-Ogre",
        "Half-Orc",
        "Half-Troll",
        "Half-Elf",
        "Gith",
        "Drow",
        "Sea-Elf",
        "Lizardman",
        "Gnome",
    ),
    "Warrior": STANDARD_RACES,
}

# Domain scoring profiles grounded in live `HELP <CLASS>`, `skills.py`, and `survival.py`
CLASS_PROFILES: dict[str, dict[str, Any]] = {
    "Ranger": {
        "solo_survivability": 0.96,
        "resource_safety": 0.95,
        "combat_versatility": 0.94,
        "alignment_freedom": 0.95,
        "research_breadth": 0.96,
        "preferred_alignment": "Neutral",
        "prime_stats": ("strength", "constitution", "dexterity", "wisdom"),
        "stat_weights": {
            "strength": 0.27,
            "constitution": 0.25,
            "dexterity": 0.20,
            "wisdom": 0.14,
            "intelligence": 0.07,
            "luck": 0.04,
            "charisma": 0.03,
        },
        "pros": [
            "HELP Ranger states they are 'the most adept class at surviving on its own'",
            "Combines Warrior melee/armor toughness with Druid healing & utility magic",
            "Uses safe mana rather than fatal Blood Points (bp==0 does not insta-kill)",
            "Flexible Neutral alignment avoids Good/Evil gear & guild lockouts",
        ],
        "cons": ["Slightly slower spell progression than pure Cleric/Mage"],
    },
    "Druid": {
        "solo_survivability": 0.90,
        "resource_safety": 0.94,
        "combat_versatility": 0.84,
        "alignment_freedom": 0.90,
        "research_breadth": 0.90,
        "preferred_alignment": "Neutral",
        "prime_stats": ("wisdom", "constitution", "intelligence", "dexterity"),
        "stat_weights": {
            "wisdom": 0.30,
            "constitution": 0.24,
            "intelligence": 0.17,
            "dexterity": 0.14,
            "strength": 0.08,
            "luck": 0.04,
            "charisma": 0.03,
        },
        "pros": ["Strong self-healing, buffs, and elemental spells on safe mana"],
        "cons": ["Lower melee durability & weapon/armor breadth than Ranger"],
    },
    "Cleric": {
        "solo_survivability": 0.88,
        "resource_safety": 0.93,
        "combat_versatility": 0.72,
        "alignment_freedom": 0.88,
        "research_breadth": 0.85,
        "preferred_alignment": "Neutral",
        "prime_stats": ("wisdom", "constitution", "strength", "intelligence"),
        "stat_weights": {
            "wisdom": 0.32,
            "constitution": 0.25,
            "strength": 0.15,
            "intelligence": 0.13,
            "dexterity": 0.08,
            "luck": 0.04,
            "charisma": 0.03,
        },
        "pros": ["Best pure healing and sanctuary sustain"],
        "cons": ["Style:S fighting-style constraint on combat spellcasting; lower melee DPS"],
    },
    "Paladin": {
        "solo_survivability": 0.86,
        "resource_safety": 0.91,
        "combat_versatility": 0.84,
        "alignment_freedom": 0.42,
        "research_breadth": 0.78,
        "preferred_alignment": "Good",
        "prime_stats": ("strength", "constitution", "wisdom", "dexterity"),
        "stat_weights": {
            "strength": 0.28,
            "constitution": 0.25,
            "wisdom": 0.20,
            "dexterity": 0.14,
            "intelligence": 0.06,
            "charisma": 0.04,
            "luck": 0.03,
        },
        "pros": ["Strong armored melee + holy heals"],
        "cons": ["Human-only; strict Good alignment lock penalizes research flexibility"],
    },
    "Warrior": {
        "solo_survivability": 0.76,
        "resource_safety": 0.92,
        "combat_versatility": 0.75,
        "alignment_freedom": 0.92,
        "research_breadth": 0.70,
        "preferred_alignment": "Neutral",
        "prime_stats": ("strength", "constitution", "dexterity", "luck"),
        "stat_weights": {
            "strength": 0.34,
            "constitution": 0.28,
            "dexterity": 0.20,
            "luck": 0.07,
            "wisdom": 0.05,
            "intelligence": 0.03,
            "charisma": 0.03,
        },
        "pros": ["High HP and simple melee reliability"],
        "cons": ["No native healing or utility spell research coverage"],
    },
    "Angel": {
        "solo_survivability": 0.83,
        "resource_safety": 0.85,
        "combat_versatility": 0.80,
        "alignment_freedom": 0.35,
        "research_breadth": 0.74,
        "preferred_alignment": "Good",
        "prime_stats": ("wisdom", "strength", "constitution", "intelligence"),
        "stat_weights": {
            "wisdom": 0.28,
            "strength": 0.22,
            "constitution": 0.22,
            "intelligence": 0.12,
            "dexterity": 0.10,
            "luck": 0.03,
            "charisma": 0.03,
        },
        "pros": ["Strong celestial combat and healing kit"],
        "cons": ["Strict Good alignment lock and specialized racial constraints (Eladrin/Aasimon)"],
    },
    "Thief": {
        "solo_survivability": 0.66,
        "resource_safety": 0.90,
        "combat_versatility": 0.72,
        "alignment_freedom": 0.90,
        "research_breadth": 0.76,
        "preferred_alignment": "Neutral",
        "prime_stats": ("dexterity", "strength", "constitution", "luck"),
        "stat_weights": {
            "dexterity": 0.35,
            "strength": 0.22,
            "constitution": 0.20,
            "luck": 0.10,
            "intelligence": 0.06,
            "wisdom": 0.04,
            "charisma": 0.03,
        },
        "pros": ["Utility stealth/lockpicking/steal discovery"],
        "cons": ["Fragile early HP without self-healing magic"],
    },
    "Assassin": {
        "solo_survivability": 0.64,
        "resource_safety": 0.89,
        "combat_versatility": 0.76,
        "alignment_freedom": 0.72,
        "research_breadth": 0.74,
        "preferred_alignment": "Neutral",
        "prime_stats": ("dexterity", "strength", "constitution", "intelligence"),
        "stat_weights": {
            "dexterity": 0.34,
            "strength": 0.24,
            "constitution": 0.20,
            "intelligence": 0.09,
            "luck": 0.07,
            "wisdom": 0.04,
            "charisma": 0.02,
        },
        "pros": ["High burst stealth melee"],
        "cons": ["Squishy without reliable healing sustain"],
    },
    "Psionicist": {
        "solo_survivability": 0.68,
        "resource_safety": 0.84,
        "combat_versatility": 0.78,
        "alignment_freedom": 0.86,
        "research_breadth": 0.80,
        "preferred_alignment": "Neutral",
        "prime_stats": ("constitution", "intelligence", "wisdom", "dexterity"),
        "stat_weights": {
            "constitution": 0.30,
            "intelligence": 0.28,
            "wisdom": 0.22,
            "dexterity": 0.11,
            "strength": 0.04,
            "luck": 0.03,
            "charisma": 0.02,
        },
        "pros": ["Strong psionic utility and teleports"],
        "cons": ["Low HP pool at levels 1-10 when soloing"],
    },
    "Augurer": {
        "solo_survivability": 0.65,
        "resource_safety": 0.85,
        "combat_versatility": 0.76,
        "alignment_freedom": 0.86,
        "research_breadth": 0.79,
        "preferred_alignment": "Neutral",
        "prime_stats": ("wisdom", "intelligence", "constitution", "dexterity"),
        "stat_weights": {
            "wisdom": 0.31,
            "intelligence": 0.27,
            "constitution": 0.20,
            "dexterity": 0.11,
            "strength": 0.05,
            "luck": 0.04,
            "charisma": 0.02,
        },
        "pros": ["Divination & magic utility"],
        "cons": ["Fragile melee survival at starter levels"],
    },
    "Mage": {
        "solo_survivability": 0.62,
        "resource_safety": 0.85,
        "combat_versatility": 0.77,
        "alignment_freedom": 0.88,
        "research_breadth": 0.82,
        "preferred_alignment": "Neutral",
        "prime_stats": ("intelligence", "wisdom", "constitution", "dexterity"),
        "stat_weights": {
            "intelligence": 0.36,
            "wisdom": 0.24,
            "constitution": 0.20,
            "dexterity": 0.10,
            "luck": 0.05,
            "strength": 0.03,
            "charisma": 0.02,
        },
        "pros": ["Extensive offensive/utility spells later on"],
        "cons": ["Lowest early HP & heavy mana dependency at levels 1-10"],
    },
    "Vampire": {
        "solo_survivability": 0.72,
        "resource_safety": 0.32,
        "combat_versatility": 0.82,
        "alignment_freedom": 0.45,
        "research_breadth": 0.62,
        "preferred_alignment": "Evil",
        "prime_stats": ("dexterity", "strength", "constitution", "intelligence"),
        "stat_weights": {
            "dexterity": 0.29,
            "strength": 0.24,
            "constitution": 0.23,
            "intelligence": 0.11,
            "wisdom": 0.06,
            "luck": 0.04,
            "charisma": 0.03,
        },
        "pros": ["Feed sustain in darkness/indoor areas"],
        "cons": ["bp==0 is FATAL; sun damage/drain blocks safe daytime surface exploration"],
    },
    "Demon": {
        "solo_survivability": 0.70,
        "resource_safety": 0.30,
        "combat_versatility": 0.80,
        "alignment_freedom": 0.38,
        "research_breadth": 0.58,
        "preferred_alignment": "Evil",
        "prime_stats": ("wisdom", "strength", "constitution", "dexterity"),
        "stat_weights": {
            "wisdom": 0.27,
            "strength": 0.25,
            "constitution": 0.24,
            "dexterity": 0.15,
            "intelligence": 0.04,
            "luck": 0.03,
            "charisma": 0.02,
        },
        "pros": ["Strong demonic offensive traits"],
        "cons": ["bp==0 is FATAL; strict Evil/blood mechanics & Baatezu/Tanarri limits"],
    },
}

# Race synergy weights & documented mechanics (grounded in live `HELP <RACE>`)
RACE_PROFILES: dict[str, dict[str, Any]] = {
    "Half-Elf": {
        "general_synergy": 0.96,
        "physical_balance": 0.92,
        "caster_balance": 0.92,
        "daylight_safe": True,
        "notes": "Balanced STR/CON/DEX + INT/WIS affinity, infravision, no sun sensitivity or alignment lock",
    },
    "Human": {
        "general_synergy": 0.91,
        "physical_balance": 0.88,
        "caster_balance": 0.88,
        "daylight_safe": True,
        "notes": "Balanced baseline stats across every role, no penalties or restrictions",
    },
    "Elf": {
        "general_synergy": 0.88,
        "physical_balance": 0.78,
        "caster_balance": 0.94,
        "daylight_safe": True,
        "notes": "High DEX/INT/magic affinity with slightly lower STR/CON",
    },
    "Dwarf": {
        "general_synergy": 0.87,
        "physical_balance": 0.93,
        "caster_balance": 0.76,
        "daylight_safe": True,
        "notes": "High CON/STR durability and poison resistance; lower DEX/magic ceiling",
    },
    "Sea-Elf": {
        "general_synergy": 0.84,
        "physical_balance": 0.82,
        "caster_balance": 0.86,
        "daylight_safe": True,
        "notes": "Aquatic utility plus balanced Elf traits",
    },
    "Drow": {
        "general_synergy": 0.76,
        "physical_balance": 0.80,
        "caster_balance": 0.90,
        "daylight_safe": False,
        "notes": "Strong stats/magic but Drow light/alignment caveats hinder daytime surface exploration",
    },
    "Gith": {
        "general_synergy": 0.81,
        "physical_balance": 0.80,
        "caster_balance": 0.85,
        "daylight_safe": True,
        "notes": "Versatile hybrid bonuses but slightly narrower cultural fit",
    },
    "Halfling": {
        "general_synergy": 0.82,
        "physical_balance": 0.80,
        "caster_balance": 0.80,
        "daylight_safe": True,
        "notes": "High DEX/saves, smaller STR/carry cap",
    },
    "Gnome": {
        "general_synergy": 0.81,
        "physical_balance": 0.74,
        "caster_balance": 0.88,
        "daylight_safe": True,
        "notes": "Strong INT/WIS caster base, lower physical weight/HP",
    },
    "Pixie": {
        "general_synergy": 0.75,
        "physical_balance": 0.62,
        "caster_balance": 0.92,
        "daylight_safe": True,
        "notes": "Innate fly and high DEX/INT but very small size/low HP",
    },
    "Half-Ogre": {
        "general_synergy": 0.83,
        "physical_balance": 0.95,
        "caster_balance": 0.60,
        "daylight_safe": True,
        "notes": "Huge STR/CON melee powerhouse, weak INT/WIS",
    },
    "Half-Orc": {
        "general_synergy": 0.82,
        "physical_balance": 0.90,
        "caster_balance": 0.68,
        "daylight_safe": True,
        "notes": "Strong STR/CON martial frame, lower mental/charisma",
    },
    "Half-Troll": {
        "general_synergy": 0.83,
        "physical_balance": 0.94,
        "caster_balance": 0.62,
        "daylight_safe": True,
        "notes": "Fast regeneration & STR/CON, fire vulnerability & low INT/WIS",
    },
    "Lizardman": {
        "general_synergy": 0.81,
        "physical_balance": 0.88,
        "caster_balance": 0.72,
        "daylight_safe": True,
        "notes": "Natural armor/swim, slightly lower mental stats",
    },
    "Eladrin": {
        "general_synergy": 0.82,
        "physical_balance": 0.84,
        "caster_balance": 0.84,
        "daylight_safe": True,
        "notes": "Celestial Angel-only race",
    },
    "Aasimon": {
        "general_synergy": 0.82,
        "physical_balance": 0.84,
        "caster_balance": 0.84,
        "daylight_safe": True,
        "notes": "Celestial Angel-only race",
    },
    "Baatezu": {
        "general_synergy": 0.72,
        "physical_balance": 0.84,
        "caster_balance": 0.78,
        "daylight_safe": True,
        "notes": "Infernal Demon-only race",
    },
    "Tanarri": {
        "general_synergy": 0.72,
        "physical_balance": 0.84,
        "caster_balance": 0.78,
        "daylight_safe": True,
        "notes": "Infernal Demon-only race",
    },
}

CANDIDATE_NAME_POOL: tuple[str, ...] = (
    "Kaelindra",
    "Thaloren",
    "Vaelorik",
    "Alderion",
    "Sylvarin",
    "Coravel",
    "Mirevyn",
    "Dorianth",
    "Loryndel",
    "Bramwell",
    "Seraphiel",
    "Caldris",
    "Khorin",
    "Evander",
)

# Live creation prompt regexes verified against tdod.org:4000
RETRY_NAME_PROMPT_RE = re.compile(r"^Name\s*:\s*$", re.IGNORECASE)
ASK_NAME_RE = re.compile(r"By what name dost thou wish to be known\s*\??", re.IGNORECASE)
NAME_CONFIRM_RE = re.compile(r"Did I get that right,\s*([A-Za-z]+)\s*\(Y/N\)\s*\??", re.IGNORECASE)
NAME_TAKEN_RE = re.compile(
    r"(?:already\s+(?:in\s+use|taken|exists)|choose\s+another\s+name|"
    r"cannot\s+use\s+that\s+name|illegal\s+name|disallowed|name\s+not\s+allowed)",
    re.IGNORECASE,
)
PICK_PASSWORD_RE = re.compile(r"Pick a good password for\s+[A-Za-z]+\s*:", re.IGNORECASE)
RETYPE_PASSWORD_RE = re.compile(r"Please retype the password to confirm\s*:", re.IGNORECASE)
SEX_PROMPT_RE = re.compile(r"What is your sex\s*\(M/F\)\s*\??", re.IGNORECASE)
CLASS_PROMPT_RE = re.compile(r"Please choose a class\s*:", re.IGNORECASE)
RACE_HELP_PROMPT_RE = re.compile(
    r"(?:Please choose a race\s*:|Type\s+HELP\s+\[RACE\]\s+for\s+more\s+information\.?)",
    re.IGNORECASE,
)
ALIGN_PROMPT_RE = re.compile(r"Choose your starting alignment\s*:", re.IGNORECASE)
STAT_ROLL_PROMPT_RE = re.compile(
    r"Hit\s*<Enter>\s*to\s*reroll\s*or\s*<Y>\s*to\s*keep\.?",
    re.IGNORECASE,
)
ANSI_PROMPT_RE = re.compile(
    r"(?:Would you like\s+(?:ANSI|color)|ANSI(?:\s*/\s*Color)?.*\((?:R/)?A/N\)|\[Y/n\]|color\s+graphics)",
    re.IGNORECASE,
)
RIP_PROMPT_RE = re.compile(r"Would you like RIP|RIP\s+graphics.*\(Y/N\)", re.IGNORECASE)
PKILL_PROMPT_RE = re.compile(
    r"(?:make\s+this\s+character\s+pkill|pkill\?\s+You\s+will\s+be\s+protected)",
    re.IGNORECASE,
)
YOUR_CHOICE_YN_RE = re.compile(
    r"^(?:Your\s+choice\s*\(\s*Y\s*/\s*N\s*\)|Choose\s*\(\s*Y\s*/\s*N\s*\))\s*:?\s*$",
    re.IGNORECASE,
)
CREATION_CONTINUE_RE = re.compile(
    r"(?:Press|Hit)\s*(?:\[|<|\()?(?:ENTER|RETURN)(?:\]|>|\))?",
    re.IGNORECASE,
)

_STAT_VALUE_RE = re.compile(
    r"\b(Strength|Intelligence|Wisdom|Dexterity|Constitution|Charisma|Luck|Copper|Silver|Electrum|Gold)\s*:\s*(\d+)",
    re.IGNORECASE,
)


def generate_secure_password(length: int = 14) -> str:
    """Generate a strong random alphanumeric password (no whitespace or control chars)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    ln = max(10, int(length))
    # Guarantee mixed upper/lower/digit entropy
    chars = [
        secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ"),
        secrets.choice("abcdefghijkmnopqrstuvwxyz"),
        secrets.choice("23456789"),
    ]
    chars.extend(secrets.choice(alphabet) for _ in range(ln - 3))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def pick_candidate_names(
    profiles_path: str | None = None,
    db: Optional[BotDatabase] = None,
    *,
    excluded_names: Optional[set[str]] = None,
) -> list[str]:
    """Return ordered pure-alpha candidate character names avoiding collisions with existing ones."""
    used: set[str] = {str(x).strip().lower() for x in (excluded_names or set()) if str(x).strip()}
    if profiles_path:
        try:
            pdata = load_profiles(profiles_path)
            for pid, pinfo in (pdata.get("profiles") or {}).items():
                used.add(str(pid).strip().lower())
                if isinstance(pinfo, dict) and pinfo.get("name"):
                    used.add(str(pinfo["name"]).strip().lower())
        except Exception:
            pass
    if db is not None:
        try:
            for row in db.list_character_creations(limit=100):
                if row.get("state") == "completed" or (row.get("error_reason") or "").startswith("name_taken"):
                    if row.get("char_name"):
                        used.add(str(row["char_name"]).strip().lower())
        except Exception:
            pass
    out = [n for n in CANDIDATE_NAME_POOL if n.lower() not in used]
    # Append deterministic pure-alpha fallback names if pool is exhausted
    for suffix in ("ar", "en", "iel", "orn", "is", "yn"):
        cand = f"Kael{suffix}"
        if cand.lower() not in used and cand not in out:
            out.append(cand)
    return out


def evaluate_all_class_race_candidates(
    db: Optional[BotDatabase] = None,
) -> dict[str, Any]:
    """Evaluate every legal (class, race) pair using documented + empirical DoD mechanics."""
    bp_fatal_claim = False
    daylight_warn_races: set[str] = set()
    help_class_notes: dict[str, str] = {}
    if db is not None:
        try:
            rows = db.conn.execute(
                "SELECT domain, subject, predicate, claim_summary, applicable_class, applicable_race FROM knowledge_claims"
            ).fetchall()
            for r in rows:
                summ = str(r["claim_summary"] or "").lower()
                if "fatal" in summ and ("bp" in summ or "blood" in summ):
                    bp_fatal_claim = True
                if "sun" in summ or "daylight" in summ:
                    if r["applicable_race"]:
                        daylight_warn_races.add(str(r["applicable_race"]).strip().lower())
        except Exception:
            pass
        try:
            for cls_name in CLASS_LEGAL_RACES:
                body = db.get_help_topic_body(cls_name.lower())
                if body:
                    help_class_notes[cls_name] = body[:400]
        except Exception:
            pass

    candidates: list[dict[str, Any]] = []
    for cls_name, legal_races in CLASS_LEGAL_RACES.items():
        c_prof = CLASS_PROFILES[cls_name]
        train_priority = CLASS_TRAIN_PRIORITY.get(cls_name.lower(), ())
        for race_name in legal_races:
            r_prof = RACE_PROFILES.get(race_name, RACE_PROFILES["Human"])
            is_hybrid_or_caster = cls_name in (
                "Ranger", "Druid", "Cleric", "Paladin", "Mage", "Augurer", "Psionicist", "Angel"
            )
            race_stat_fit = (
                0.52 * r_prof["physical_balance"] + 0.48 * r_prof["caster_balance"]
                if cls_name in ("Ranger", "Paladin", "Angel", "Vampire", "Demon")
                else (
                    0.35 * r_prof["physical_balance"] + 0.65 * r_prof["caster_balance"]
                    if is_hybrid_or_caster
                    else (0.78 * r_prof["physical_balance"] + 0.22 * r_prof["caster_balance"])
                )
            )
            race_synergy = round(0.55 * r_prof["general_synergy"] + 0.45 * race_stat_fit, 4)
            if (not r_prof.get("daylight_safe", True)) or (race_name.lower() in daylight_warn_races):
                race_synergy = max(0.2, race_synergy - 0.14)

            res_safety = float(c_prof["resource_safety"])
            if bp_fatal_claim and cls_name in ("Vampire", "Demon"):
                res_safety = max(0.15, res_safety - 0.08)

            total = (
                0.28 * float(c_prof["solo_survivability"])
                + 0.22 * res_safety
                + 0.16 * float(c_prof["combat_versatility"])
                + 0.14 * float(c_prof["alignment_freedom"])
                + 0.12 * float(c_prof["research_breadth"])
                + 0.08 * race_synergy
            )
            # Small bonus when class skill-training table explicitly supports class mechanics
            if train_priority:
                total += 0.008

            candidates.append(
                {
                    "class_name": cls_name,
                    "race": race_name,
                    "alignment": str(c_prof["preferred_alignment"]),
                    "score": round(total, 5),
                    "breakdown": {
                        "solo_survivability": round(float(c_prof["solo_survivability"]), 3),
                        "resource_safety": round(res_safety, 3),
                        "combat_versatility": round(float(c_prof["combat_versatility"]), 3),
                        "alignment_freedom": round(float(c_prof["alignment_freedom"]), 3),
                        "research_breadth": round(float(c_prof["research_breadth"]), 3),
                        "race_synergy": round(race_synergy, 3),
                    },
                    "prime_stats": list(c_prof["prime_stats"]),
                    "pros": list(c_prof["pros"]),
                    "cons": list(c_prof["cons"]),
                    "race_notes": r_prof["notes"],
                    "help_excerpt_present": cls_name in help_class_notes,
                }
            )

    candidates.sort(
        key=lambda x: (-float(x["score"]), x["class_name"], x["race"])
    )
    winner = candidates[0]
    runner_ups: list[dict[str, Any]] = []
    seen_cls: set[str] = {winner["class_name"]}
    for item in candidates[1:]:
        if item["class_name"] not in seen_cls:
            runner_ups.append(item)
            seen_cls.add(item["class_name"])
        if len(runner_ups) >= 5:
            break

    reasoning = (
        f"Selected {winner['race']} {winner['class_name']} ({winner['alignment']}) with composite score "
        f"{winner['score']:.4f} out of {len(candidates)} verified legal (class, race) combinations. "
        f"HELP Ranger documents Ranger as 'the most adept class at surviving on its own', combining "
        f"warrior weapons/armor survivability with druid self-healing and utility spells without "
        f"Vampire/Demon fatal bp==0 or sunlight penalties, without Cleric Style:S combat casting limits, "
        f"and without Paladin/Angel rigid Good alignment locks. Half-Elf adds balanced physical/mental "
        f"attributes ({winner['race_notes']}). Top runner-up classes evaluated: "
        + "; ".join(
            f"{ru['race']} {ru['class_name']} ({ru['score']:.4f}: {', '.join(ru['cons'])})"
            for ru in runner_ups[:4]
        )
        + "."
    )

    return {
        "selected": winner,
        "runner_ups_by_class": runner_ups,
        "ranked_candidates": candidates,
        "total_legal_combinations": len(candidates),
        "optimization_reasoning": reasoning,
    }


def _canonical_class_name(raw_name: Optional[str]) -> Optional[str]:
    clean = re.sub(r"\s+", " ", str(raw_name or "").strip())
    if not clean:
        return None
    low = clean.lower()
    for known in KNOWN_CLASSES:
        if known.lower() == low:
            return known
    for known in CLASS_PROFILES:
        if known.lower() == low:
            return known
    return None


def is_remort_class_eligible(
    class_name: Optional[str],
    *,
    first_class: Optional[str] = None,
    race: Optional[str] = None,
    alignment: Optional[int] = None,
    strict_race_check: bool = False,
) -> tuple[bool, str]:
    """Validate whether `class_name` is legal for remort/dualclass selection.

    CRITICAL INVARIANT: Angel and Demon are NEVER eligible remort classes.
    """
    raw = str(class_name or "").strip()
    if not raw:
        return False, "empty_class_name"
    low = raw.lower()
    if low in INELIGIBLE_REMORT_CLASSES:
        return False, f"ineligible_remort_class:{raw}"
    canon = _canonical_class_name(raw)
    if not canon:
        return False, f"unknown_class:{raw}"
    if canon.lower() in INELIGIBLE_REMORT_CLASSES:
        return False, f"ineligible_remort_class:{canon}"

    if first_class:
        from dod_bot_pkg.db import split_class_names

        held = {c.strip().lower() for c in split_class_names(str(first_class))}
        if str(first_class).strip():
            held.add(str(first_class).strip().lower())
        if canon.lower() in held:
            return False, f"duplicate_existing_class:{canon}"

    if strict_race_check and race:
        race_low = str(race).strip().lower()
        legal = [r.lower() for r in CLASS_LEGAL_RACES.get(canon, ())]
        if legal and race_low not in legal:
            return False, f"race_ineligible:{race}->{canon}"

    if alignment is not None:
        c_prof = CLASS_PROFILES.get(canon) or {}
        pref = str(c_prof.get("preferred_alignment") or "Neutral").lower()
        if pref == "good" and int(alignment) < -350 and canon == "Paladin":
            return False, f"alignment_incompatible:{alignment}->{canon}"

    return True, "eligible"


def select_remort_second_class(
    first_class: str,
    *,
    race: Optional[str] = None,
    alignment: Optional[int] = None,
    available_classes: Optional[list[str]] = None,
    db: Optional[BotDatabase] = None,
    knowledge: Optional[Any] = None,
    world_intel: Optional[Any] = None,
) -> dict[str, Any]:
    """Select the highest-scoring eligible 2nd class for DoD `dualclass`.

    Strictly excludes `Angel` and `Demon`, excludes classes already held,
    accounts for the DoD -10% 2nd-class skill cap penalty, and consults
    unified knowledge when available.
    """
    pool_raw = list(available_classes) if available_classes else list(KNOWN_CLASSES)
    pool: list[str] = []
    seen_low: set[str] = set()
    for item in pool_raw:
        canon = _canonical_class_name(item) or str(item or "").strip()
        if not canon:
            continue
        if canon.lower() not in seen_low:
            seen_low.add(canon.lower())
            pool.append(canon)

    dual_guidance: dict[str, Any] = {}
    if knowledge is not None and hasattr(knowledge, "query_unified_guidance"):
        try:
            dual_guidance = knowledge.query_unified_guidance(
                "dualclass",
                domain="mechanic",
                entity_type="command",
                world_intel=world_intel,
            )
        except Exception:
            dual_guidance = {}

    excluded_reasons: dict[str, str] = {}
    candidates: list[dict[str, Any]] = []
    first_low = str(first_class or "").strip().lower()

    # Synergy boost matrix for complementary DoD class combinations
    synergy_bonuses: dict[str, tuple[str, ...]] = {
        "ranger": ("Warrior", "Cleric", "Druid", "Mage", "Thief"),
        "warrior": ("Ranger", "Cleric", "Druid", "Mage", "Thief"),
        "cleric": ("Warrior", "Ranger", "Paladin", "Mage", "Druid"),
        "druid": ("Warrior", "Ranger", "Cleric", "Mage", "Thief"),
        "mage": ("Warrior", "Cleric", "Ranger", "Thief", "Druid"),
        "thief": ("Warrior", "Ranger", "Mage", "Cleric", "Assassin"),
        "paladin": ("Cleric", "Warrior", "Mage", "Druid"),
        "assassin": ("Warrior", "Mage", "Cleric", "Thief"),
        "augurer": ("Warrior", "Cleric", "Ranger", "Thief"),
        "psionicist": ("Warrior", "Cleric", "Ranger", "Thief"),
        "vampire": ("Warrior", "Mage", "Thief", "Assassin"),
    }
    preferred_pair = [c.lower() for c in synergy_bonuses.get(first_low, ())]

    for cls_name in pool:
        ok, why = is_remort_class_eligible(
            cls_name,
            first_class=first_class,
            race=race,
            alignment=alignment,
            strict_race_check=False,
        )
        if not ok:
            excluded_reasons[cls_name] = why
            continue

        c_prof = CLASS_PROFILES.get(cls_name)
        if c_prof is None:
            excluded_reasons[cls_name] = f"no_class_profile:{cls_name}"
            continue

        race_legal = True
        if race:
            legal_races = [r.lower() for r in CLASS_LEGAL_RACES.get(cls_name, ())]
            if legal_races and str(race).strip().lower() not in legal_races:
                race_legal = False

        res_safety = float(c_prof["resource_safety"])
        base_score = (
            0.30 * float(c_prof["solo_survivability"])
            + 0.24 * res_safety
            + 0.18 * float(c_prof["combat_versatility"])
            + 0.14 * float(c_prof["alignment_freedom"])
            + 0.14 * float(c_prof["research_breadth"])
        )

        # Penalize fatal BP=0 / blood dependency in 2nd class (exacerbated by -10% skill cap)
        if cls_name.lower() == "vampire":
            base_score -= 0.22
        if not race_legal:
            base_score -= 0.18

        if cls_name.lower() in preferred_pair:
            rank_idx = preferred_pair.index(cls_name.lower())
            base_score += max(0.02, 0.08 - 0.015 * rank_idx)

        cls_guidance_tier = None
        if knowledge is not None and hasattr(knowledge, "query_unified_guidance"):
            try:
                cg = knowledge.query_unified_guidance(
                    cls_name,
                    domain="mechanic",
                    entity_type="class",
                    world_intel=world_intel,
                )
                cls_guidance_tier = cg.get("provenance_tier")
                if cg.get("best_claims"):
                    base_score += 0.015
            except Exception:
                pass

        # Alignment match heuristic
        if alignment is not None:
            pref_align = str(c_prof.get("preferred_alignment") or "Neutral").lower()
            if pref_align == "good" and int(alignment) < 0:
                base_score -= 0.10
            elif pref_align == "evil" and int(alignment) > 0:
                base_score -= 0.12

        candidates.append(
            {
                "class_name": cls_name,
                "score": round(base_score, 5),
                "race_legal": race_legal,
                "preferred_alignment": str(c_prof.get("preferred_alignment") or "Neutral"),
                "provenance_tier": cls_guidance_tier,
                "pros": list(c_prof.get("pros") or []),
                "cons": list(c_prof.get("cons") or []),
            }
        )

    candidates.sort(key=lambda x: (-float(x["score"]), x["class_name"]))
    selected = candidates[0]["class_name"] if candidates else None
    if selected and selected.lower() in INELIGIBLE_REMORT_CLASSES:
        raise RuntimeError(f"Forbidden remort class selected: {selected}")

    rationale = (
        f"Selected '{selected}' as second class after '{first_class}' "
        f"(excluded {', '.join(sorted(INELIGIBLE_REMORT_CLASSES))}; accounts for -10% Class 2 skill cap)."
        if selected
        else f"No eligible remort second class found after excluding {', '.join(sorted(INELIGIBLE_REMORT_CLASSES))}."
    )
    return {
        "selected_class": selected,
        "first_class": first_class,
        "candidates": candidates,
        "excluded_reasons": excluded_reasons,
        "ineligible_enforced": sorted(INELIGIBLE_REMORT_CLASSES),
        "skill_max_penalty_pct": 10,
        "dualclass_guidance_tier": dual_guidance.get("provenance_tier"),
        "rationale": rationale,
    }



def parse_ability_roll(lines: list[str] | str) -> Optional[dict[str, Any]]:
    """Parse live DoD `-=Ability Scores=-` & `-=Starting Money=-` block."""
    text = "\n".join(strip_ansi(l) for l in lines) if isinstance(lines, list) else strip_ansi(lines)
    stats: dict[str, int] = {}
    money: dict[str, int] = {}
    for m in _STAT_VALUE_RE.finditer(text):
        key = m.group(1).strip().lower()
        val = int(m.group(2))
        if key in ("copper", "silver", "electrum", "gold"):
            money[key] = val
        else:
            stats[key] = val

    required_stats = ("strength", "intelligence", "wisdom", "dexterity", "constitution", "charisma", "luck")
    if not all(k in stats for k in required_stats):
        return None
    total_stats = sum(stats[k] for k in required_stats)
    return {
        "stats": stats,
        "total_stats": total_stats,
        "min_stat": min(stats[k] for k in required_stats),
        "max_stat": max(stats[k] for k in required_stats),
        "money": money,
    }


def score_ability_roll(
    roll: dict[str, Any],
    *,
    class_name: str = "Ranger",
) -> dict[str, Any]:
    """Score a starting stat roll according to target class attribute priorities."""
    canon_cls = _canonical_class_name(class_name)
    if canon_cls is None or canon_cls not in CLASS_PROFILES:
        raise ValueError(f"Unknown class profile for ability scoring: {class_name!r}")
    stats = dict(roll.get("stats") or {})
    required_stats = (
        "strength",
        "intelligence",
        "wisdom",
        "dexterity",
        "constitution",
        "charisma",
        "luck",
    )
    missing = [k for k in required_stats if k not in stats or stats.get(k) is None]
    if missing:
        raise ValueError(f"Incomplete stats for ability scoring (missing: {', '.join(missing)})")

    c_prof = CLASS_PROFILES[canon_cls]
    weights: dict[str, float] = dict(c_prof["stat_weights"])
    prime_stats: tuple[str, ...] = tuple(c_prof["prime_stats"])

    weighted_avg = sum(float(stats[k]) * w for k, w in weights.items())
    prime_sum = sum(int(stats[k]) for k in prime_stats[:3])
    total = int(roll.get("total_stats") or sum(int(stats[k]) for k in required_stats))
    min_stat = int(roll.get("min_stat") or min(int(stats[k]) for k in required_stats))
    top_prime = int(stats[prime_stats[0]])
    second_prime = int(stats[prime_stats[1]])

    # Composite quality metric centered around ~80-115 scale
    composite = weighted_avg * 4.5 + float(total) * 0.35 + (top_prime * 1.1) + (second_prime * 0.8)
    if min_stat <= 7:
        composite -= 3.5

    return {
        "composite_score": round(composite, 3),
        "weighted_avg": round(weighted_avg, 3),
        "prime_top1": top_prime,
        "prime_top2": second_prime,
        "prime_top3_sum": prime_sum,
        "total_stats": total,
        "min_stat": min_stat,
    }


def should_keep_ability_roll(
    roll: dict[str, Any],
    *,
    class_name: str = "Ranger",
    rerolls_done: int = 0,
    max_rerolls: int = 18,
    seen_scores: Optional[list[float]] = None,
) -> tuple[bool, str]:
    """Decide whether to keep the current starting stat roll or press <Enter> to reroll."""
    scored = score_ability_roll(roll, class_name=class_name)
    comp = float(scored["composite_score"])
    total = int(scored["total_stats"])
    p1 = int(scored["prime_top1"])
    p2 = int(scored["prime_top2"])
    min_s = int(scored["min_stat"])

    if rerolls_done >= max(0, int(max_rerolls)):
        return True, f"max_reroll_budget_reached:{rerolls_done}"

    # Exceptional roll: immediately keep
    if total >= 98 and p1 >= 16 and p2 >= 15 and min_s >= 10:
        return True, f"exceptional_roll(total={total},p1={p1},p2={p2})"

    # After 3+ rolls, keep strong DoD rolls (empirical DoD mean ~81, top rolls 88-92+)
    if rerolls_done >= 3 and total >= 90 and p1 >= 15 and p2 >= 13 and min_s >= 9:
        return True, f"strong_primary_roll(total={total},p1={p1},p2={p2})"

    if rerolls_done >= 5 and total >= 88 and p1 >= 15 and min_s >= 9 and comp >= 114.0:
        return True, f"solid_early_roll(total={total},p1={p1},score={comp:.2f})"

    # Adaptive secretary-rule acceptance in second half of reroll budget
    history = list(seen_scores or [])
    if rerolls_done >= max(8, int(max_rerolls * 0.45)) and history:
        best_prev = max(history)
        if comp >= best_prev * 0.96 and total >= 84 and p1 >= 14 and min_s >= 9:
            return True, f"best_seen_in_window(score={comp:.2f},best_prev={best_prev:.2f})"

    # Late safety accept: avoid settling for a weak roll (<82) at budget exhaustion
    if rerolls_done >= max(13, int(max_rerolls) - 4) and total >= 82 and p1 >= 13 and min_s >= 8:
        return True, f"late_budget_solid_roll(total={total},p1={p1})"

    return False, f"reroll_for_higher_prime_or_total(total={total},p1={p1},p2={p2},score={comp:.2f})"


def classify_creation_prompt(
    plain_line: str,
    recent_lines: Optional[list[str]] = None,
) -> Optional[str]:
    """Identify interactive DoD creation prompt lines from plain Telnet output."""
    s = strip_ansi(plain_line).strip()
    if not s:
        return None
    if NAME_TAKEN_RE.search(s):
        return "name_taken"
    if NAME_PROMPT_RE.search(s) or RETRY_NAME_PROMPT_RE.match(s):
        return "login_or_new"
    if ASK_NAME_RE.search(s):
        return "ask_name"
    if NAME_CONFIRM_RE.search(s):
        return "confirm_name"
    if PICK_PASSWORD_RE.search(s):
        return "pick_password"
    if RETYPE_PASSWORD_RE.search(s):
        return "retype_password"
    if PASSWORD_PROMPT_RE.match(s):
        return "existing_password"
    if SEX_PROMPT_RE.search(s):
        return "ask_sex"
    if CLASS_PROMPT_RE.search(s):
        return "ask_class"
    if RACE_HELP_PROMPT_RE.search(s):
        return "ask_race"
    if ALIGN_PROMPT_RE.search(s):
        return "ask_alignment"
    if STAT_ROLL_PROMPT_RE.search(s):
        return "roll_stats"
    if YOUR_CHOICE_YN_RE.match(s):
        ctx = " ".join(strip_ansi(x).lower() for x in (recent_lines or [])[-8:])
        if "pkill" in ctx:
            return "ask_pkill"
        if "rip" in ctx:
            return "ask_rip"
        if "ansi" in ctx or "color" in ctx:
            return "ask_ansi"
        return "ask_ambiguous_yn"
    if PKILL_PROMPT_RE.search(s) and "(y/n)" in s.lower():
        return "ask_pkill"
    if RIP_PROMPT_RE.search(s):
        return "ask_rip"
    if ANSI_PROMPT_RE.search(s):
        return "ask_ansi"
    if PRESS_ENTER_RE.search(s) or CREATION_CONTINUE_RE.search(s):
        return "press_enter"
    if FADING_WORLD_RE.search(s):
        return "fading_world"
    return None


class ResearchCharacterCreator:
    """Orchestrates live autonomous character optimization, creation, recovery, and verification."""

    def __init__(
        self,
        brain: Any,
        *,
        host: Optional[str] = None,
        port: Optional[int] = None,
        env: Optional[Mapping[str, str]] = None,
        max_rerolls: int = 18,
        connect_timeout_sec: float = 10.0,
        step_timeout_sec: float = 15.0,
    ) -> None:
        self.brain = brain
        mud_cfg = resolve_mud_connection_config(brain.config, env=env)
        self.host = str(host or mud_cfg["mud_host"]).strip()
        self.port = int(port if port is not None else mud_cfg["mud_port"])
        self._env = env
        self.max_rerolls = max(1, int(max_rerolls))
        self.connect_timeout_sec = max(0.5, float(connect_timeout_sec))
        self.step_timeout_sec = max(1.0, float(step_timeout_sec))

        self.client: Optional[TelnetLineClient] = None
        self._prompt_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._screen_lines: list[str] = []
        self._transcript: list[str] = []
        self._secrets_runtime: list[str] = []

    def _assert_allowed(self) -> None:
        if getattr(self.brain, "_simulation_isolated", False):
            raise RuntimeError("Character creation cannot run under simulation isolation.")
        if self.brain.is_mudlet_gameplay_locked():
            raise ResearchTransportDisabledError(
                "Direct Telnet research character creation is disabled because Mudlet-only gameplay mode is active."
            )
        active = self.brain.active_transport_mode()
        if active in ("luasocket", "http"):
            raise RuntimeError(f"simultaneous_transport_forbidden:mudlet_active:{active}")

    def _scrub(self, text: str) -> str:
        secrets_list = list(self.brain._get_active_secrets()) + list(self._secrets_runtime)
        return scrub_log_text(text, extra_secrets=secrets_list)

    def _on_raw_bytes(self, chunk: bytes) -> None:
        self.brain.on_raw_telnet_bytes(chunk)

    def _on_line(self, raw_ansi: str, plain: str, is_prompt_hint: bool) -> None:
        self.brain.on_incoming_line(raw_ansi, plain, is_prompt_hint=is_prompt_hint)

    def _on_disconnect(self, reason: str) -> None:
        cap = getattr(self.brain, "_pending_capture", None)
        if cap is not None:
            cap.done.set()
        self._prompt_queue.put_nowait({"kind": "disconnected", "line": reason, "lines": list(self._screen_lines)})

    def _handle_creation_line(self, scrubbed_raw: str, clean_plain: str, *, is_prompt: bool = False) -> bool:
        _ = scrubbed_raw
        s = clean_plain.strip()
        if s:
            safe_s = self._scrub(s)
            self._screen_lines.append(safe_s)
            if len(self._transcript) < 300:
                self._transcript.append(safe_s)
        if is_prompt:
            buf = list(self._screen_lines)
            self._screen_lines.clear()
            self._prompt_queue.put_nowait({"kind": "world_prompt", "line": s, "lines": buf})
            return True
        kind = classify_creation_prompt(s, recent_lines=self._screen_lines)
        if kind is not None and kind != "fading_world":
            buf = list(self._screen_lines)
            self._screen_lines.clear()
            self._prompt_queue.put_nowait({"kind": kind, "line": s, "lines": buf})
            return True
        return False

    async def _next_prompt(self, timeout_sec: Optional[float] = None) -> dict[str, Any]:
        return await asyncio.wait_for(
            self._prompt_queue.get(),
            timeout=float(timeout_sec if timeout_sec is not None else self.step_timeout_sec),
        )

    async def _send_creation_cmd(
        self,
        command: str,
        *,
        cooldown_key: str,
        allow_empty: bool = False,
        log_as: Optional[str] = None,
        allow_repeat: bool = False,
    ) -> list[str]:
        res = await self.brain.gate.send(
            command,
            cooldown_key=cooldown_key,
            respect_cooldown=False,
            allow_empty=allow_empty,
            log_as=log_as,
            allow_repeat_during_chargen=allow_repeat,
        )
        return list(res.lines or [])

    def _make_runtime_session(self, profile_id: str, char_name: str, race: str, class_name: str, password: str) -> ActiveCharacterSession:
        return ActiveCharacterSession(
            profile=CharacterProfile(
                profile_id=profile_id,
                name=char_name,
                race=race,
                class_name=class_name,
                preferred_prompt_style="bot",
            ),
            credentials=CharacterCredentials(account_or_name=char_name, password=password),
            trusted_players=frozenset(),
        )

    def _clear_prompt_queue(self) -> None:
        while not self._prompt_queue.empty():
            try:
                self._prompt_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _open_creation_connection(self) -> TelnetLineClient:
        self._assert_allowed()
        self._screen_lines.clear()
        self._clear_prompt_queue()
        client = TelnetLineClient(
            host=self.host,
            port=self.port,
            on_line=self._on_line,
            on_raw_bytes=self._on_raw_bytes,
            on_disconnect=self._on_disconnect,
            prompt_flush_delay_sec=0.08,
            fallback_flush_delay_sec=0.25,
            connect_timeout_sec=self.connect_timeout_sec,
        )
        self.client = client
        self.brain.login.prepare_for_character_creation()
        self.brain.attach_dev_research_telnet(client, research_session=None)
        self.brain.attach_char_creation_handler(self._handle_creation_line)
        gate_locked = bool(getattr(self.brain, "gate", None) and self.brain.gate.is_locked_out())
        db_ks = bool(self.brain.db.get_kv("kill_switch_active", False))
        if getattr(self.brain, "_user_botstop_tripped", False) or db_ks or gate_locked:
            raise FailedActionError("failed_action: kill switch (#botstop) or CommandGate lockout active")
        self.brain.kill_switch_active = False
        self.brain.ensure_live_capture_started(
            label="dev_char_creation",
            source="dev_telnet_research",
        )
        await client.connect()
        return client

    async def _close_creation_connection(self, *, send_quit: bool = False) -> None:
        self.brain.detach_char_creation_handler()
        if send_quit and self.brain.login.is_logged_in and not self.brain.kill_switch_active:
            try:
                await self.brain.login.send_quit()
            except Exception:
                pass
        if self.client is not None:
            try:
                await self.client.close(reason="creation_complete", notify_disconnect=False)
            except Exception:
                pass
            self.client = None
        self.brain.detach_dev_research_telnet(reason="creation_complete")

    async def _verify_entered_character(
        self,
        *,
        creation_id: str,
        char_name: str,
        profile_id: str,
        sex: str,
        chosen_class: str,
        chosen_race: str,
        chosen_alignment: str,
        optimization: dict[str, Any],
        stat_rolls: list[dict[str, Any]],
        accepted_stats: dict[str, Any],
        rerolls_done: int,
        password: str,
    ) -> dict[str, Any]:
        """Post-entry setup: Hilorex reply, prompt config, score/eq/inv/look verification, and DB/profile save."""
        if self.brain.login.hilorex_prompt_seen and not self.brain.login.hilorex_answered:
            await self.brain.login.answer_hilorex_say_no()

        # Verify actual identity/stats immediately
        await self.brain._inspect_score_step()
        try:
            await self.brain.prompt_manager.apply_verified_bot_config()
            if int(self.brain.db.get_character_state().get("prompt_verified") or 0) == 0:
                await self.brain.prompt_manager.verify_and_enable_bot_prompts()
        except Exception as exc:
            logger.info("Post-creation prompt config note: %s", exc)

        eq_inv_room = await self.brain._inspect_eq_inv_and_room()
        try:
            await self.brain.skills.sync_practice_status(force=True)
        except Exception:
            pass
        try:
            k_summary = (
                self.brain.inspect_persistent_knowledge()
                if hasattr(self.brain, "inspect_persistent_knowledge")
                else {"ready": False}
            )
            if not k_summary.get("ready"):
                await self.brain._startup_minimal_knowledge()
        except Exception:
            pass

        # Refresh score once prompt is verified so live vitals/vnum are captured too
        await self.brain._inspect_score_step()
        st = dict(self.brain.db.get_character_state() or {})
        obs_name = str(st.get("char_name") or "").strip()
        obs_cls = str(st.get("class_name") or "").strip()
        if obs_name and obs_name.lower() != char_name.lower():
            raise RuntimeError(f"entered_character_name_mismatch:{obs_name}!={char_name}")
        if obs_cls and chosen_class.lower() not in obs_cls.lower():
            raise RuntimeError(f"entered_character_class_mismatch:{obs_cls}!={chosen_class}")

        verified_score = {
            "char_name": obs_name or char_name,
            "level": int(st.get("level") or 1),
            "class_name": obs_cls or chosen_class,
            "race": st.get("race") or chosen_race,
            "alignment": st.get("alignment"),
            "alignment_label": st.get("alignment_label"),
            "hp_cur": st.get("hp_cur"),
            "hp_max": st.get("hp_max"),
            "resource_type": st.get("resource_type"),
            "resource_cur": st.get("resource_cur"),
            "resource_max": st.get("resource_max"),
            "mv_cur": st.get("mv_cur"),
            "mv_max": st.get("mv_max"),
            "strength": st.get("strength"),
            "intelligence": st.get("intelligence"),
            "wisdom": st.get("wisdom"),
            "dexterity": st.get("dexterity"),
            "constitution": st.get("constitution"),
            "charisma": st.get("charisma"),
            "luck": st.get("luck"),
            "room_vnum": st.get("room_vnum"),
            "room_key": st.get("room_key"),
            "room_area": st.get("room_area"),
            "room_title": st.get("room_title"),
            "inventory_count": st.get("inventory_count"),
            "equipment_count": (
                st.get("equipment_count")
                if st.get("equipment_count") is not None
                else (
                    self.brain.db.get_kv("equipped_slot_count")
                    if self.brain.db.get_kv("equipped_slot_count") is not None
                    else len(self.brain.db.get_equipped_gear())
                )
            ),
            "prompt_verified": bool(st.get("prompt_verified")),
            "hilorex_say_no_done": bool(self.brain.login.hilorex_answered or self.brain.db.get_kv("hilorex_say_no_done", False)),
            "inspected_steps": eq_inv_room,
        }

        prof_res = save_research_profile_and_credentials(
            self.brain.config.profiles_path,
            self.brain.config.credentials_path,
            profile_id=profile_id,
            char_name=str(verified_score["char_name"]),
            race=str(verified_score["race"]),
            class_name=str(verified_score["class_name"]),
            preferred_prompt_style="bot",
            password=password,
            role="dev_research",
            set_as_research_char=True,
            preserve_active_character=True,
        )
        # Verify credential persistence across both dedicated research and normal LoginManager loaders
        verify_res_sess = load_research_character_session(
            self.brain.config.profiles_path,
            self.brain.config.credentials_path,
            character_id=profile_id,
            env_path=self.brain.config.env_file,
            env=self._env,
        )
        verify_norm_sess = load_active_character_session(
            self.brain.config.profiles_path,
            self.brain.config.credentials_path,
            character_id=profile_id,
            env_path=self.brain.config.env_file,
            env=self._env,
        )
        if (
            verify_res_sess is None
            or verify_res_sess.credentials is None
            or not verify_res_sess.credentials.get_password_for_login()
            or verify_norm_sess is None
            or verify_norm_sess.credentials is None
            or not verify_norm_sess.credentials.get_password_for_login()
        ):
            raise RuntimeError(f"credential_persistence_verification_failed:{profile_id}")

        runtime_sess = self._make_runtime_session(
            profile_id,
            str(verified_score["char_name"]),
            str(verified_score["race"]),
            str(verified_score["class_name"]),
            password,
        )
        self.brain.use_character_session(runtime_sess)

        row = self.brain.db.upsert_character_creation(
            creation_id,
            char_name=str(verified_score["char_name"]),
            profile_id=profile_id,
            sex=sex,
            chosen_class=chosen_class,
            chosen_race=chosen_race,
            chosen_alignment=chosen_alignment,
            optimization_reasoning=optimization["optimization_reasoning"],
            evaluated_candidates=optimization["ranked_candidates"][:20],
            stat_rolls_history=stat_rolls,
            accepted_stats=accepted_stats,
            state="completed",
            rerolls_done=rerolls_done,
            last_prompt="world_entered",
            raw_transcript=self._transcript,
            verified_score=verified_score,
            error_reason=None,
            completed=True,
        )
        return {
            "created": True,
            "reused": False,
            "creation_record": row,
            "profile_save": prof_res,
            "verified_score": verified_score,
        }

    async def ensure_research_character(
        self,
        *,
        preferred_name: Optional[str] = None,
        sex: str = "M",
        force_new: bool = False,
        close_after_verify: bool = True,
    ) -> dict[str, Any]:
        """Ensure an autonomous dedicated research character exists, recovering interrupted attempts or creating a new one."""
        self._assert_allowed()
        gate_locked = bool(getattr(self.brain, "gate", None) and self.brain.gate.is_locked_out())
        db_ks = bool(self.brain.db.get_kv("kill_switch_active", False))
        if getattr(self.brain, "_user_botstop_tripped", False) or db_ks or gate_locked:
            raise FailedActionError("failed_action: kill switch (#botstop) active")

        sex_clean = "F" if str(sex or "M").strip().upper().startswith("F") else "M"

        # 1. Check whether a research character already exists in profiles/credentials
        if not force_new:
            existing_sess = load_research_character_session(
                self.brain.config.profiles_path,
                self.brain.config.credentials_path,
                env_path=self.brain.config.env_file,
                env=self._env,
            )
            if existing_sess is not None and not is_placeholder_profile(existing_sess.profile):
                rec = self.brain.db.get_character_creation(existing_sess.profile.name)
                has_pw = bool(
                    existing_sess.credentials is not None
                    and existing_sess.credentials.get_password_for_login()
                )
                if has_pw:
                    if rec is None or rec.get("state") == "completed":
                        self.brain.use_character_session(existing_sess)
                        return {
                            "created": False,
                            "reused": True,
                            "recovery_required": False,
                            "reason": "existing_research_character_ready",
                            "char_name": existing_sess.profile.name,
                            "profile_id": existing_sess.profile.profile_id,
                            "creation_record": rec,
                        }
                elif rec is None or rec.get("state") not in ("planned", "name_submitted", "aborted"):
                    # Preserve existing character identity (e.g. Vaelorik); never silently create a replacement or invent passwords
                    self.brain.use_character_session(existing_sess)
                    return {
                        "created": False,
                        "reused": False,
                        "recovery_required": True,
                        "reason": "missing_credentials_for_existing_research_character",
                        "char_name": existing_sess.profile.name,
                        "profile_id": existing_sess.profile.profile_id,
                        "creation_record": rec,
                        "recovery_options": [
                            "Supply the existing character's password via `python3 -m dod_bot_pkg.dev_research --character research --recover-credentials`, `DOD_RESEARCH_CHAR_PASSWORD`, or gitignored `dod_local_credentials.json`.",
                            "Or complete a supported server-side password reset first; pass `--force-new` only if you intentionally want a new research character.",
                        ],
                    }

        # 2. Check for an interrupted creation attempt that already persisted local credentials
        resume_row: Optional[dict[str, Any]] = None
        resume_password: Optional[str] = None
        if not force_new:
            resumable_states = {
                "password_set",
                "sex_selected",
                "class_selected",
                "race_selected",
                "alignment_selected",
                "rolling_stats",
                "stats_accepted",
                "entering_world",
                "verifying",
                "interrupted",
            }
            for row in self.brain.db.list_character_creations(limit=10):
                err_txt = str(row.get("error_reason") or "")
                if err_txt.startswith("name_taken"):
                    continue
                if row.get("state") in resumable_states:
                    cand_sess = load_research_character_session(
                        self.brain.config.profiles_path,
                        self.brain.config.credentials_path,
                        character_id=row.get("profile_id"),
                        env_path=self.brain.config.env_file,
                    )
                    if cand_sess and cand_sess.credentials and cand_sess.credentials.get_password_for_login():
                        resume_row = row
                        resume_password = cand_sess.credentials.get_password_for_login()
                        break

        optimization = evaluate_all_class_race_candidates(self.brain.db)
        selected = optimization["selected"]
        chosen_class = str(selected["class_name"])
        chosen_race = str(selected["race"])
        chosen_alignment = str(selected["alignment"])

        candidate_names: list[str] = []
        if resume_row and resume_row.get("char_name"):
            candidate_names.append(str(resume_row["char_name"]))
        if preferred_name and str(preferred_name).strip().isalpha():
            p_clean = str(preferred_name).strip().capitalize()
            if p_clean not in candidate_names:
                candidate_names.append(p_clean)
        for nm in pick_candidate_names(self.brain.config.profiles_path, self.brain.db):
            if nm not in candidate_names:
                candidate_names.append(nm)

        name_idx = 0
        max_name_attempts = min(6, len(candidate_names))
        last_error = "creation_not_started"

        while name_idx < max_name_attempts:
            char_name = candidate_names[name_idx]
            profile_id = re.sub(r"[^a-z0-9_]+", "_", char_name.lower()).strip("_")
            creation_id = (
                str(resume_row["creation_id"])
                if (resume_row and resume_row.get("char_name", "").lower() == char_name.lower())
                else f"cc_{uuid.uuid4().hex[:12]}"
            )
            password = (
                resume_password
                if (resume_password and resume_row and resume_row.get("char_name", "").lower() == char_name.lower())
                else generate_secure_password(14)
            )
            if password not in self._secrets_runtime:
                self._secrets_runtime.append(password)
            self.brain.use_character_session(
                self._make_runtime_session(profile_id, char_name, chosen_race, chosen_class, password)
            )

            stat_rolls: list[dict[str, Any]] = []
            seen_roll_scores: list[float] = []
            accepted_stats: dict[str, Any] = {}
            rerolls_done = 0
            unparsed_rolls = 0

            self.brain.db.upsert_character_creation(
                creation_id,
                char_name=char_name,
                profile_id=profile_id,
                sex=sex_clean,
                chosen_class=chosen_class,
                chosen_race=chosen_race,
                chosen_alignment=chosen_alignment,
                optimization_reasoning=optimization["optimization_reasoning"],
                evaluated_candidates=optimization["ranked_candidates"][:20],
                state="planned",
                last_prompt="connecting",
            )

            try:
                await self._open_creation_connection()
                sent_new = False
                tried_existing_resume = bool(
                    resume_row and resume_row.get("char_name", "").lower() == char_name.lower()
                )
                sent_resume_probe = False
                step_limit = 65
                steps_taken = 0
                restart_with_next_name = False

                while steps_taken < step_limit:
                    steps_taken += 1
                    if getattr(self.brain, "_user_botstop_tripped", False) or self.brain.kill_switch_active:
                        raise FailedActionError("failed_action: #botstop active during character creation")
                    if self.brain.is_mudlet_gameplay_locked():
                        raise ResearchTransportDisabledError("Transitioned to Mudlet gameplay during character creation")

                    ev = await self._next_prompt()
                    kind = ev["kind"]
                    line = str(ev.get("line") or "")
                    lines = list(ev.get("lines") or [])

                    if kind == "disconnected":
                        last_error = f"disconnected:{line}"
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            sex=sex_clean,
                            chosen_class=chosen_class,
                            chosen_race=chosen_race,
                            chosen_alignment=chosen_alignment,
                            stat_rolls_history=stat_rolls,
                            accepted_stats=accepted_stats,
                            state="interrupted",
                            rerolls_done=rerolls_done,
                            last_prompt=last_error,
                            raw_transcript=self._transcript,
                            error_reason=last_error,
                        )
                        raise ConnectionError(last_error)

                    if kind == "world_prompt":
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            sex=sex_clean,
                            chosen_class=chosen_class,
                            chosen_race=chosen_race,
                            chosen_alignment=chosen_alignment,
                            stat_rolls_history=stat_rolls,
                            accepted_stats=accepted_stats,
                            state="verifying",
                            rerolls_done=rerolls_done,
                            last_prompt=line,
                            raw_transcript=self._transcript,
                        )
                        self.brain.detach_char_creation_handler()
                        # Wait briefly for LoginManager queue if not yet marked LOGGED_IN
                        if not self.brain.login.is_logged_in:
                            await self.brain.login.ensure_logged_in(timeout_sec=5.0)
                        result = await self._verify_entered_character(
                            creation_id=creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            sex=sex_clean,
                            chosen_class=chosen_class,
                            chosen_race=chosen_race,
                            chosen_alignment=chosen_alignment,
                            optimization=optimization,
                            stat_rolls=stat_rolls,
                            accepted_stats=accepted_stats,
                            rerolls_done=rerolls_done,
                            password=password,
                        )
                        if close_after_verify:
                            await self._close_creation_connection(send_quit=True)
                        else:
                            result["active_client"] = self.client
                            result["capture_id"] = self.brain.ensure_live_capture_started(
                                label="dev_char_creation",
                                source="dev_telnet_research",
                            )
                            self.client = None
                        return result

                    if kind == "login_or_new":
                        if tried_existing_resume and not sent_resume_probe and not sent_new:
                            # Test whether interrupted character was already persisted on server
                            sent_resume_probe = True
                            await self._send_creation_cmd(
                                char_name,
                                cooldown_key=f"creation:resume_name:{char_name.lower()}",
                            )
                        else:
                            sent_new = True
                            await self._send_creation_cmd(
                                "NEW",
                                cooldown_key=f"creation:new:{name_idx}",
                            )
                        continue

                    if kind == "existing_password":
                        if tried_existing_resume and resume_password:
                            # Checkpointed character already existed on server: authenticate directly
                            self.brain.detach_char_creation_handler()
                            self.brain.login.state = LoginState.WAIT_PASSWORD
                            await self._send_creation_cmd(
                                password,
                                cooldown_key="login:password",
                                log_as="***PASSWORD***",
                            )
                            ok_login = await self.brain.login.ensure_logged_in(timeout_sec=20.0)
                            if not ok_login:
                                raise RuntimeError(f"resume_login_failed:{self.brain.login.last_error}")
                            result = await self._verify_entered_character(
                                creation_id=creation_id,
                                char_name=char_name,
                                profile_id=profile_id,
                                sex=sex_clean,
                                chosen_class=chosen_class,
                                chosen_race=chosen_race,
                                chosen_alignment=chosen_alignment,
                                optimization=optimization,
                                stat_rolls=stat_rolls,
                                accepted_stats=accepted_stats,
                                rerolls_done=rerolls_done,
                                password=password,
                            )
                            if close_after_verify:
                                await self._close_creation_connection(send_quit=True)
                            else:
                                result["active_client"] = self.client
                                result["capture_id"] = self.brain.ensure_live_capture_started(
                                    label="dev_char_creation",
                                    source="dev_telnet_research",
                                )
                                self.client = None
                            return result
                        # Character name already belongs to another player: reconnect & pick a new name
                        last_error = f"name_taken:{char_name}"
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            state="aborted",
                            last_prompt=line,
                            raw_transcript=self._transcript,
                            error_reason=last_error,
                        )
                        restart_with_next_name = True
                        break

                    if kind == "name_taken":
                        last_error = f"name_taken:{char_name}:{line}"
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            state="aborted",
                            last_prompt=line,
                            raw_transcript=self._transcript,
                            error_reason=last_error,
                        )
                        restart_with_next_name = True
                        break

                    if kind == "ask_name":
                        tried_existing_resume = False
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            state="name_submitted",
                            last_prompt=line,
                            raw_transcript=self._transcript,
                        )
                        await self._send_creation_cmd(
                            char_name,
                            cooldown_key=f"creation:name:{name_idx}",
                        )
                        continue

                    if kind == "confirm_name":
                        await self._send_creation_cmd(
                            "y",
                            cooldown_key=f"creation:confirm_name:{name_idx}",
                        )
                        continue

                    if kind == "pick_password":
                        # Save credential locally ONLY (never SQLite) BEFORE sending password
                        save_research_profile_and_credentials(
                            self.brain.config.profiles_path,
                            self.brain.config.credentials_path,
                            profile_id=profile_id,
                            char_name=char_name,
                            race=chosen_race,
                            class_name=chosen_class,
                            preferred_prompt_style="bot",
                            password=password,
                            role="dev_research",
                            set_as_research_char=True,
                            preserve_active_character=True,
                        )
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            state="password_set",
                            last_prompt=line,
                            raw_transcript=self._transcript,
                        )
                        await self._send_creation_cmd(
                            password,
                            cooldown_key=f"creation:pick_pw:{name_idx}",
                            log_as="***PASSWORD***",
                        )
                        continue

                    if kind == "retype_password":
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            state="password_set",
                            last_prompt=line,
                            raw_transcript=self._transcript,
                        )
                        await self._send_creation_cmd(
                            password,
                            cooldown_key=f"creation:retype_pw:{name_idx}",
                            log_as="***PASSWORD***",
                        )
                        continue

                    if kind == "ask_sex":
                        await self._send_creation_cmd(
                            sex_clean,
                            cooldown_key=f"creation:sex:{name_idx}",
                        )
                        continue

                    if kind == "ask_class":
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            sex=sex_clean,
                            chosen_class=chosen_class,
                            state="class_selected",
                            last_prompt=line,
                            raw_transcript=self._transcript,
                        )
                        await self._send_creation_cmd(
                            chosen_class,
                            cooldown_key=f"creation:class:{chosen_class.lower()}",
                        )
                        continue

                    if kind == "ask_race":
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            sex=sex_clean,
                            chosen_class=chosen_class,
                            chosen_race=chosen_race,
                            state="race_selected",
                            last_prompt=line,
                            raw_transcript=self._transcript,
                        )
                        await self._send_creation_cmd(
                            chosen_race,
                            cooldown_key=f"creation:race:{chosen_race.lower()}",
                        )
                        continue

                    if kind == "ask_alignment":
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            sex=sex_clean,
                            chosen_class=chosen_class,
                            chosen_race=chosen_race,
                            chosen_alignment=chosen_alignment,
                            state="alignment_selected",
                            last_prompt=line,
                            raw_transcript=self._transcript,
                        )
                        await self._send_creation_cmd(
                            chosen_alignment,
                            cooldown_key=f"creation:alignment:{chosen_alignment.lower()}",
                        )
                        continue

                    if kind == "roll_stats":
                        parsed_roll = parse_ability_roll(lines)
                        keep = False
                        reason = "unparsed_roll_reroll"
                        scored_info: dict[str, Any] = {}
                        if parsed_roll is not None:
                            unparsed_rolls = 0
                            scored_info = score_ability_roll(parsed_roll, class_name=chosen_class)
                            keep, reason = should_keep_ability_roll(
                                parsed_roll,
                                class_name=chosen_class,
                                rerolls_done=rerolls_done,
                                max_rerolls=self.max_rerolls,
                                seen_scores=seen_roll_scores,
                            )
                            seen_roll_scores.append(float(scored_info["composite_score"]))
                            stat_rolls.append(
                                {
                                    "roll_index": len(stat_rolls) + 1,
                                    "stats": parsed_roll["stats"],
                                    "total_stats": parsed_roll["total_stats"],
                                    "money": parsed_roll.get("money", {}),
                                    "composite_score": scored_info["composite_score"],
                                    "decision": "keep" if keep else "reroll",
                                    "reason": reason,
                                }
                            )
                        else:
                            unparsed_rolls += 1
                            if unparsed_rolls >= 5:
                                raise RuntimeError(f"unparsed_ability_roll_limit:{line}")
                            keep = False

                        if keep:
                            accepted_stats = stat_rolls[-1] if stat_rolls else {"decision": "keep", "reason": reason}
                            self.brain.db.upsert_character_creation(
                                creation_id,
                                char_name=char_name,
                                profile_id=profile_id,
                                stat_rolls_history=stat_rolls,
                                accepted_stats=accepted_stats,
                                state="stats_accepted",
                                rerolls_done=rerolls_done,
                                last_prompt=line,
                                raw_transcript=self._transcript,
                            )
                            await self._send_creation_cmd(
                                "Y",
                                cooldown_key=f"creation:keep_stats:{name_idx}",
                            )
                        else:
                            rerolls_done += 1
                            self.brain.db.upsert_character_creation(
                                creation_id,
                                char_name=char_name,
                                profile_id=profile_id,
                                stat_rolls_history=stat_rolls,
                                state="rolling_stats",
                                rerolls_done=rerolls_done,
                                last_prompt=line,
                                raw_transcript=self._transcript,
                            )
                            await self._send_creation_cmd(
                                "",
                                cooldown_key="creation:roll_stats",
                                allow_empty=True,
                                log_as="<ENTER_REROLL>",
                                allow_repeat=True,
                            )
                        continue

                    if kind == "ask_ambiguous_yn":
                        raise RuntimeError(f"ambiguous_creation_yn_prompt:{line}")

                    if kind == "ask_pkill":
                        await self._send_creation_cmd(
                            "N",
                            cooldown_key=f"creation:pkill:{steps_taken}",
                        )
                        continue

                    if kind == "ask_ansi":
                        low_line = line.lower()
                        if (
                            "(a/n)" in low_line
                            or "(r/a/n)" in low_line
                            or "ansi or no" in low_line
                            or ("ascii" in low_line and "ansi" in low_line)
                        ):
                            reply = "A"
                        else:
                            reply = "Y"
                        await self._send_creation_cmd(
                            reply,
                            cooldown_key=f"creation:ansi:{steps_taken}",
                        )
                        continue

                    if kind == "ask_rip":
                        await self._send_creation_cmd(
                            "N",
                            cooldown_key=f"creation:rip:{steps_taken}",
                        )
                        continue

                    if kind == "press_enter":
                        self.brain.db.upsert_character_creation(
                            creation_id,
                            char_name=char_name,
                            profile_id=profile_id,
                            state="entering_world",
                            last_prompt=line,
                            raw_transcript=self._transcript,
                        )
                        await self._send_creation_cmd(
                            "",
                            cooldown_key="creation:press_enter",
                            allow_empty=True,
                            log_as="<ENTER>",
                            allow_repeat=True,
                        )
                        continue

                await self._close_creation_connection(send_quit=False)
                if restart_with_next_name:
                    name_idx += 1
                    continue
                raise RuntimeError(f"character_creation_step_limit:{last_error}")
            except (asyncio.TimeoutError, TimeoutError):
                last_error = "creation_prompt_timeout"
                self.brain.db.upsert_character_creation(
                    creation_id,
                    char_name=char_name,
                    profile_id=profile_id,
                    stat_rolls_history=stat_rolls,
                    accepted_stats=accepted_stats,
                    state="interrupted",
                    rerolls_done=rerolls_done,
                    last_prompt="timeout",
                    raw_transcript=self._transcript,
                    error_reason=last_error,
                )
                await self._close_creation_connection(send_quit=False)
                raise
            except Exception as exc:
                self.brain.db.upsert_character_creation(
                    creation_id,
                    char_name=char_name,
                    profile_id=profile_id,
                    stat_rolls_history=stat_rolls,
                    accepted_stats=accepted_stats,
                    state="interrupted",
                    rerolls_done=rerolls_done,
                    raw_transcript=self._transcript,
                    error_reason=self._scrub(str(exc))[:300],
                )
                await self._close_creation_connection(send_quit=False)
                raise

        raise RuntimeError(f"exhausted_candidate_names:{last_error}")
