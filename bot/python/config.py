"""Configuration for the Dawn of Demise Python brain.

All game-specific behaviors that depend on unverified help files or MUD output
remain explicitly gated here so nothing is invented or assumed.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class BotConfig:
    host: str = "127.0.0.1"
    port: int = 4765
    db_path: str = "dod_master.db"

    # Pacing rules (Ground Rule 3):
    # - Non-combat commands: random 0.8s to 2.5s jitter
    # - Combat decisions: 0.0s delay (never delayed)
    non_combat_min_delay: float = 0.8
    non_combat_max_delay: float = 2.5
    combat_delay: float = 0.0

    # Vampire / Demon Blood Point (bp) safety rules (Ground Rule 9):
    # bp reaching 0 is FATAL. Until exact refill/flee thresholds and commands
    # are confirmed from pasted `help` / `score` output, keep conservative buffers.
    bp_refill_threshold_pct: float = 0.35
    bp_critical_flee_pct: float = 0.20
    bp_absolute_floor: int = 15

    # Standardized prompts (Ground Rule 10):
    # %r must be tested against `score` / current room before trusting it.
    # Format embeds explicit BOT| markers so prompt vs fprompt parsing is unambiguous
    # across all 13 classes and includes %a (alignment), %x/%X (xp), %c (opponent),
    # %d (time of day), %S (stance/position if verified), and %r (room vnum).
    standard_prompt_cmd: str = (
        "prompt [BOT|%h/%Hhp %m/%Mm %b/%Bbp %v/%Vmv %a %x/%X %d Room:<#%r>] > "
    )
    standard_fprompt_cmd: str = (
        "fprompt <BOTF|%h/%Hhp %m/%Mm %b/%Bbp %v/%Vmv %a %x/%X %d Room:<#%r> Opp:%c> "
    )
    # Note: Psionicists use psi; once `help prompt` output is pasted we will verify
    # the exact psi token (e.g. %p/%P vs %m/%M) before deploying standardized prompts.
    allow_auto_set_prompt: bool = False


KNOWN_CLASSES = (
    "Mage",
    "Cleric",
    "Thief",
    "Warrior",
    "Vampire",
    "Druid",
    "Ranger",
    "Augurer",
    "Paladin",
    "Assassin",
    "Demon",
    "Angel",
    "Psionicist",
)

KNOWN_RACES = (
    "Human",
    "Dwarf",
    "Elf",
    "Halfling",
    "Pixie",
    "Half-Elf",
    "Half-Ogre",
    "Half-Orc",
    "Half-Troll",
    "Gith",
    "Sea-elf",
    "Drow",
    "Lizardmen",
    "Gnome",
    "Baatezu",
    "Tanarri",
    "Eladrin",
    "Aasimon",
)
