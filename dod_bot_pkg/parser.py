"""Strict fact-based parser for Dawn of Demise (SMAUG-based MUD)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")

NORMAL_PROMPT_RE = re.compile(
    r"^\[(\d+)/(\d+)hp\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)mv\s+Room:\s*<#(\d+)>\s*\]\s*>\s*$",
    re.IGNORECASE,
)
STARTER_PROMPT_RE = re.compile(
    r"^<(\d+)(?:/(\d+))?hp\s+(\d+)(?:/(\d+))?([A-Za-z]+)\s+(\d+)(?:/(\d+))?mv\s+[\(\[]([^)\]]+)[\)\]]\s*>\s*$",
    re.IGNORECASE,
)
COMBAT_PROMPT_RE = re.compile(
    r"^<(\d+)/(\d+)hp\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)mv\s+(\d+)/(\d+)\s+(-?\d+)\s*>\[([^\]]+)\]\s*$",
    re.IGNORECASE,
)
BOT_PROMPT_RE = re.compile(
    r"^\[BOT\|(\d+)/(\d+)hp\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)mv\s+(-?\d+)\s+(\d+)/(\d+)\s+([^\s\]]+)(?:\s+(.*?))?\s*\]\s*>\s*$",
    re.IGNORECASE,
)
BOT_FPROMPT_RE = re.compile(
    r"^<BOTF\|(\d+)/(\d+)hp\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)mv\s+(-?\d+)\s+(\d+)/(\d+)\s+([^\s>]+)(?:\s+(.*?))?\s*>\s*$",
    re.IGNORECASE,
)
PAGER_PROMPT_RE = re.compile(
    r"(?:\[\s*(?:Press\s+(?:Enter|Return)|Hit\s+(?:Return|Enter))(?:\s+to\s+continue)?\s*\]|"
    r"\(\s*C\s*\)\s*ontinue(?:.*\b\(\s*Q\s*\)\s*uit)?|"
    r"--\s*More\s*--|\[\s*More\s*\]|\[Continue\?\])",
    re.IGNORECASE,
)

HLIST_HEADER_RE = re.compile(r"^Help Topics in level range (\d+) to (\d+):$")
HLIST_FOOTER_RE = re.compile(r"^\s*\d+\s+pages?\s+found\.?\s*$", re.IGNORECASE)
HLIST_ENTRY_START_RE = re.compile(r"^\s*(\d+)\s+(.+)$")
KEYWORD_TOKEN_RE = re.compile(r"'([^']+)'|(\S+)")
SLIST_ENTRY_RE = re.compile(
    r"(Spell|Skill|Weapon|Tongue)\s+(\d+):\s+(.+?)\s*\((\d+)%\)"
)

HUNGER_LINES = {
    "You are a mite peckish.": 1,
    "You are really hungry.": 2,
}

THIRST_LINES = {
    "You are getting thirsty.": 1,
    "Your mouth is parched.": 2,
    "You are really thirsty.": 2,
}

HUNGER_RE = re.compile(
    r"\b(?:You are (?:\w+\s+)?hungry|You are STARVING|starving to death|famished|a mite peckish)\b",
    re.IGNORECASE,
)

THIRST_RE = re.compile(
    r"\b(?:You are (?:\w+\s+)?thirsty|DYING of THIRST|dying of thirst|parched)\b",
    re.IGNORECASE,
)

_DMG_AMOUNT_TAIL = r"(?:\s+for\s+(\d+)\s+(?:points?\s+of\s+|hp\s+of\s+|hit\s*points?\s+of\s+)?damage)?(?:\s*\[(\d+)\])?"

SMAUG_DAMAGE_SEVERITY: dict[str, int] = {
    "barely scratch": 1, "barely scratches": 1,
    "scratch": 2, "scratches": 2,
    "graze": 3, "grazes": 3, "brush": 3, "brushes": 3,
    "bruise": 4, "bruises": 4,
    "hit": 5, "hits": 5,
    "injure": 6, "injures": 6,
    "wound": 7, "wounds": 7,
    "maul": 8, "mauls": 8,
    "thrash": 9, "thrashes": 9,
    "decimate": 10, "decimates": 10,
    "devastate": 11, "devastates": 11,
    "maim": 12, "maims": 12,
    "mutilate": 13, "mutilates": 13,
    "disembowel": 14, "disembowels": 14,
    "eviscerate": 15, "eviscerates": 15,
    "massacre": 16, "massacres": 16,
    "obliterate": 17, "obliterates": 17,
    "annihilate": 18, "annihilates": 18,
    "smite": 19, "smites": 19,
}

_NON_COMBAT_COPULAS = frozenset({
    "is", "are", "was", "were", "has", "have", "had", "will", "would",
    "can", "could", "may", "might", "shall", "should", "must",
    "seems", "looks", "feels", "wears", "fades", "misses", "miss",
})

COMBAT_EVENT_CATEGORIES: frozenset[str] = frozenset({
    "player_damage_dealt",
    "player_damage_received",
    "healing",
    "regeneration",
    "dot_damage",
    "miss",
    "dodge",
    "parry",
    "block",
    "save_or_resist",
    "spell_or_skill_failure",
    "affect_applied",
    "affect_removed",
    "combat_termination",
    "unknown",
})

OUTGOING_SMITE_RE = re.compile(
    rf"^Your (.+?) (\*{{2,4}}\s+[A-Z]+\s+\*{{2,4}}) (.+?){_DMG_AMOUNT_TAIL}[!.]?$"
)
OUTGOING_MULTI_WORD_HIT_RE = re.compile(
    rf"^Your (.+?) (barely scratch(?:es)?|does UNSPEAKABLE things to) (.+?){_DMG_AMOUNT_TAIL}[!.]?$",
    re.IGNORECASE,
)
OUTGOING_DIRECT_HIT_RE = re.compile(
    rf"^(?:"
    rf"You (bash|backstab|circle|kick|gouge|stun|disarm|trip) (.+?){_DMG_AMOUNT_TAIL}[!.]?|"
    rf"You (barely scratch|scratch|graze|brush|bruise|hit|injure|wound|maul|thrash|"
    rf"decimate|devastate|maim|MUTILATE|DISEMBOWEL|EVISCERATE|MASSACRE|OBLITERATE|"
    rf"ANNIHILATE|slash|bite|strike|claw|stab|pierce|crush|cleave|smite|blast) (.+?)\s+for\s+(\d+)\s+(?:points?\s+of\s+|hp\s+of\s+|hit\s*points?\s+of\s+)?(?:damage|hit\s*points?|hp)[!.]?"
    rf")$",
    re.IGNORECASE,
)
OUTGOING_HIT_RE = re.compile(
    rf"^Your (.+?) ([A-Za-z]+) (.+?){_DMG_AMOUNT_TAIL}[!.]?$"
)
INCOMING_SMITE_RE = re.compile(
    rf"^(.+?)(?:'s|s') (.+?) (\*{{2,4}}\s+[A-Z]+\s+\*{{2,4}}) you{_DMG_AMOUNT_TAIL}[.!]$"
)
INCOMING_MULTI_WORD_HIT_RE = re.compile(
    rf"^(.+?)(?:'s|s') (.+?) (barely scratch(?:es)?|does UNSPEAKABLE things to) you{_DMG_AMOUNT_TAIL}[.!]$",
    re.IGNORECASE,
)
INCOMING_HIT_RE = re.compile(
    rf"^(.+?)(?:'s|s') (.+?) ([a-zA-Z]+) you{_DMG_AMOUNT_TAIL}[.!]$"
)
INCOMING_DIRECT_HIT_RE = re.compile(
    rf"^(.+?)\s+(barely scratches?|hits|slashes|bites|strikes|mauls|claws|attacks|"
    rf"stings|gnaws|scratches|grazes|brushes|bruises|injures|wounds|thrashes|"
    rf"decimates|devastates|maims|mutilates|disembowels|eviscerates|massacres|"
    rf"obliterates|annihilates|crushes|bashes|rips|tears|pummels|smites|chars|"
    rf"burns|blasts|stabs|backstabs|kicks|breathes(?: on)?)\s+you{_DMG_AMOUNT_TAIL}[.!]?$",
    re.IGNORECASE,
)
OUTGOING_MISS_RE = re.compile(
    r"^(?:You miss (.+?)|Your (.+?) misses (.+?))[.!]$",
    re.IGNORECASE,
)
INCOMING_MISS_RE = re.compile(
    r"^(?:(.+?)(?:'s|s') (.+?) misses you|(.+?) misses you(?:\s+completely)?|(.+?) tries to (?:hit|strike|attack) you,?\s+but misses)[.!]$",
    re.IGNORECASE,
)
AVOIDANCE_RE = re.compile(
    r"^You (dodge|parry|block) (.+?)(?:'s|s') (.+?)[.!]$",
    re.IGNORECASE,
)
AVOIDANCE_SHIELD_RE = re.compile(
    r"^You (shield block|deflect) (.+?)(?:'s|s') (.+?)(?:\s+with your shield)?[.!]$",
    re.IGNORECASE,
)
OUTGOING_AVOIDANCE_RE = re.compile(
    r"^(.+?) (dodges|parries|blocks|shield blocks|deflects) your (.+?)[.!]$",
    re.IGNORECASE,
)
COMBAT_RESIST_RE = re.compile(
    r"^(?:"
    r"(.+?)\s+is\s+(?:completely\s+)?(immune)\s+to\s+(?:your\s+)?([^.!]+?)|"
    r"(.+?)\s+(?:is|seems)\s+(?:completely\s+)?(unaffected)\s+by\s+(?:your\s+)?([^.!]+?)|"
    r"(.+?)\s+(?:is|seems)\s+(?:completely\s+)?(unaffected)|"
    r"(.+?)\s+(resists|saves against)\s+(?:your\s+)?([^.!]+?)|"
    r"Your\s+([^.!]+?)\s+has\s+(no effect)\s+on\s+([^.!]+?)|"
    r"You\s+(resist|save against)\s+(.+?)(?:'s\s+([^.!]+?))?"
    r")[.!]?$",
    re.IGNORECASE,
)
COMBAT_SKILL_FAIL_RE = re.compile(
    r"^(?:"
    r"You lost your concentration[.!]?|"
    r"You fail(?:ed)?(?:\s+to\s+(?:cast|perform|use|land|execute)\s+(.+?)|\s+your\s+(.+?))?[.!]?|"
    r"Your\s+(?:spell|skill|attack|cast|(.+?))\s+(?:fumbles?|backfires?|fizzles?)(?:\s+(.*))?[.!]?|"
    r"You fumble(?:\s+(?:your\s+)?(.+?))?[.!]?|"
    r"You\s+(?:don't|do not)\s+have\s+enough\s+(?:mana|blood|bp|psi|movement)[.!]?|"
    r"Not enough\s+(?:mana|blood|bp|psi)(?:\s+to\s+cast.*)?[.!]?|"
    r"Your\s+(.+?)\s+fails\s+against\s+(.+?)[.!]?"
    r")$",
    re.IGNORECASE,
)
COMBAT_HEAL_RE = re.compile(
    r"^(?:"
    r"Your light wounds mend and your pain ebbs slightly[.!]?|"
    r"Your\s+(?:light\s+|serious\s+|critical\s+|mortal\s+)?wounds\s+(?:mend|begin to close)(?:\s+.*)?[.!]?|"
    r"You heal(?:\s+yourself)?(?:\s+for\s+(\d+)\s+(?:hit\s*points?|hp))?[.!]?|"
    r"(.+?)\s+heals you(?:\s+with\s+(.+?))?(?:\s+for\s+(\d+)\s+(?:hit\s*points?|hp))?[.!]?|"
    r"You feel\s+(?:much\s+)?better!?|"
    r"A warm feeling fills your body\.?|"
    r"You (?:restore|recover)\s+(\d+)\s+(?:hit\s*points?|hp)(?:\s+from\s+(.+?))?[.!]?"
    r")$",
    re.IGNORECASE,
)
COMBAT_REGEN_RE = re.compile(
    r"^(?:"
    r"You regenerate(?:\s+(\d+)\s+(?:hit\s*points?|hp|mana|blood|bp|psi|move(?:ment)?))?(?:\s+.*)?[.!]?|"
    r"You feel regenerated[.!]?|"
    r"Your\s+(?:body|wounds|mana|blood)\s+regenerates?(?:\s+(\d+)\s+(?:hit\s*points?|hp|mana|bp))?[.!]?|"
    r"(?:Natural|Innately|Your)\s+regeneration\s+restores(?:\s+(\d+)\s+(?:hit\s*points?|hp|mana|bp))?(?:\s+.*)?[.!]?"
    r")$",
    re.IGNORECASE,
)
COMBAT_DOT_RE = re.compile(
    r"^(?:"
    r"You shiver and suffer(?:\s+from\s+(.+?))?(?:\s+for\s+(\d+)\s+(?:points?\s+of\s+)?damage)?[.!]?|"
    r"You burn from\s+(.+?)(?:\s+for\s+(\d+)\s+(?:points?\s+of\s+)?damage)?[.!]?|"
    r"You take\s+(\d+)\s+(?:points?\s+of\s+)?(?:([A-Za-z]+)\s+)?damage\s+from\s+(?:the\s+)?(.+?)[.!]?|"
    r"You suffer\s+(\d+)\s+(?:points?\s+of\s+)?(poison|acid|fire|cold|bleeding|disease|plague|necrotic)\s+damage[.!]?|"
    r"(Your bleeding wounds|Poison|The poison|Acid|Fire|Flames|Plague)\s+(?:hurt|burn|burns|ravage|ravages|sicken|sickens|damage|damages)\s+(?:you|in your veins|through your veins|your veins|your flesh|your body)(?:\s+for\s+(\d+)\s+(?:points?\s+of\s+)?damage)?[.!]?"
    r")$",
    re.IGNORECASE,
)
AFFECT_REMOVED_RE = re.compile(
    r"^(?:"
    r"(?:The|Your)\s+(.+?)\s+(?:spell\s+)?(?:wears\s+off|fades(?:\s+away)?)\.?|"
    r"(?:The\s+)?(magic|spell|aura|glow)\s+(?:around you\s+|on you\s+)?fades(?:\s+away)?\.?|"
    r"You\s+(?:feel\s+less|no\s+longer\s+feel)\s+(.+?)\.?|"
    r"You are no longer\s+(poisoned|blind|cursed|charmed|confused|paralyzed|weakened|affected by .+?)\.?|"
    r"A warm feeling runs through your body\.?|"
    r"The (poison|curse)\s+(?:is\s+(?:neutralized|lifted|removed)|has been removed|fades)\.?|"
    r"Your vision returns\.?|You can see again\.?"
    r")$",
    re.IGNORECASE,
)
AFFECT_APPLIED_RE = re.compile(
    r"^(?:"
    r"You\s+(?:are|feel)\s+(?:very\s+)?(poison(?:ed)?)\.?|"
    r"You are sickened by\s+(poison)\.?|"
    r"You\s+(?:have been|are)\s+(blinded)\.?|"
    r"You can't see a thing!|Everything goes dark\.|"
    r"You feel (?:very\s+)?(cursed|unclean)\.?|"
    r"A dark (curse) settles.+|"
    r"You feel (?:more )?(righteous|armored|protected|invigorated)\.?|"
    r"You feel someone protecting you.*|"
    r"You are surrounded by (?:a |an )(.+?) aura\.|"
    r"A (?:white|blue|red|golden|translucent|shimmering) (?:aura|shield|glow|mist) .+|"
    r"You glow with a .+ light\.|"
    r"Your skin turns (?:to stone|hard as bark)\.|"
    r"Your eyes tingle\."
    r")$",
    re.IGNORECASE,
)
PLAYER_DEATH_RE = re.compile(r"^You have been KILLED!!$", re.IGNORECASE)
LEVEL_UP_RE = re.compile(
    r"^You\s+(?:raise\s+a\s+level|have\s+gained\s+a\s+level|are\s+now\s+level\s+(\d+)|have\s+raised\s+to\s+level\s+(\d+))(?:\s*(.*))?$",
    re.IGNORECASE,
)
LEVEL_GAIN_RE = re.compile(
    r"^(?:Your\s+gain\s+is\s*:|You\s+(?:gain|receive)\s+\d+\s+(?:hit\s*points?|hp|mana|psi|blood|bp|move(?:ment)?|mv|practice\s+(?:sessions?|points?)|practices?|prac|train(?:ing)?\s+(?:sessions?|points?)|trains?)\b)",
    re.IGNORECASE,
)
MOB_DEAD_RE = re.compile(r"^(.+?) is DEAD!!$")
XP_RE = re.compile(r"^You receive (\d+) experience points\.$")
CORPSE_LOOT_COIN_RE = re.compile(
    r"^You get (\d+) (copper|silver|gold|platinum|mithril) pieces? from the corpse of (.+?)\.$",
    re.IGNORECASE,
)
CORPSE_LOOT_ITEM_RE = re.compile(
    r"^You get (.+?) from the corpse of (.+?)\.$"
)
CORPSE_HEADER_ONLY_RE = re.compile(r"^the corpse of (.+?) holds:\s*$", re.IGNORECASE)
CORPSE_HOLDS_RE = re.compile(r"^the corpse of (.+?) holds:\s*(.+?)\.?$", re.IGNORECASE)
BODY_PART_RE = re.compile(
    r"^(?:"
    r"(.+?)'s ([A-Za-z][A-Za-z ]+?) is sliced from (?:his|her|its|their) dead body|"
    r"(.+?)'s (?:severed )?([A-Za-z][A-Za-z ]+?) (?:falls|drops|hits) to the ground"
    r")\.?$",
    re.IGNORECASE,
)
MOB_LOOK_EQUIP_RE = re.compile(r"^<([^>]+)>\s+(.+)$")
ITEM_FLAG_TAG_RE = re.compile(
    r"\((Magical|Glowing|Humming|Invis|Red Aura|Blue Aura|Hidden|Hum|Glow)\)",
    re.IGNORECASE,
)
_MOB_DIRS_PAT = r"(?:north|south|east|west|northeast|northwest|southeast|southwest|up|down|above|below)"
MOB_ARRIVAL_RE = re.compile(
    rf"^(.+?)\s+(?:"
    rf"(?:arrives|appears)(?:\s+(?:(up|down|in)|(?:(?:up|down|in)\s+)?from\s+(?:the\s+)?({_MOB_DIRS_PAT})))?|"
    rf"(?:floats|walks|flies|rushes|charges|slithers|crawls)\s+(?:(up|down|in)|(?:(?:up|down|in)\s+)?from\s+(?:the\s+)?({_MOB_DIRS_PAT}))|"
    rf"has\s+arrived)\.?$",
    re.IGNORECASE,
)
MOB_DEPARTURE_RE = re.compile(
    r"^(.+?)\s+(?:leaves|floats|walks|flies|rushes|slithers|crawls|heads)\s+(?:to\s+(?:the\s+)?)?"
    r"(north|south|east|west|northeast|northwest|southeast|southwest|up|down|away)\.?$",
    re.IGNORECASE,
)
MOB_FLOAT_ARRIVAL_RE = MOB_ARRIVAL_RE
MOB_GREETING_RE = re.compile(
    r"^(.+?)\s+(?:looks up from (?:his|her|its|their) work momentarily as .+? enters|greets you(?: warmly| coldly| with a nod)?|welcomes you.*)\.?$",
    re.IGNORECASE,
)
MOB_TELL_RE = re.compile(
    r"^(.+?)\s+(?:tells you|whispers to you|asks you|says(?: to you)?)[,:]\s+[\"'](.+)[\"']$",
    re.IGNORECASE,
)
AMBIENT_ROOM_RE = re.compile(
    r"^(?:"
    r"The sound of a hammer against metal,?\s+comes from the [a-z]+\.|"
    r"The clash of steel can be heard in the distance\.|"
    r"The chest of armor in the corner beckons you near it\.|"
    r"You hear seagulls in the distance.*|"
    r"(?:You hear|A faint) .+ in the distance[.!]?"
    r")$",
    re.IGNORECASE,
)
EXITS_DISPLAY_RE = re.compile(r"^\[?\s*Exits:\s*(.*?)\]?\s*$", re.IGNORECASE)

_EXIT_DIR_ALIASES = {
    "n": "north", "north": "north",
    "s": "south", "south": "south",
    "e": "east", "east": "east",
    "w": "west", "west": "west",
    "u": "up", "up": "up",
    "d": "down", "down": "down",
    "ne": "northeast", "northeast": "northeast",
    "nw": "northwest", "northwest": "northwest",
    "se": "southeast", "southeast": "southeast",
    "sw": "southwest", "southwest": "southwest",
}


@dataclass(frozen=True)
class ParsedExitToken:
    direction: str
    is_closed: bool = False


def parse_exit_tokens(exits_inner: str) -> list[ParsedExitToken]:
    cleaned = exits_inner.strip()
    if not cleaned or cleaned.lower() == "none":
        return []
    tokens = cleaned.split()
    out: list[ParsedExitToken] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        raw_no_punct = tok.rstrip(".,;:")
        is_closed = (tok.startswith("(") and tok.endswith(")")) or (
            raw_no_punct.startswith("(") and raw_no_punct.endswith(")")
        )
        bare = re.sub(r"[^a-z]", "", tok.lower())
        canon = _EXIT_DIR_ALIASES.get(bare)
        if canon:
            next_closed = False
            if i + 1 < len(tokens) and tokens[i + 1].rstrip(".,;:").lower() in ("[closed]", "(closed)"):
                next_closed = True
                i += 1
            out.append(ParsedExitToken(direction=canon, is_closed=is_closed or next_closed))
        i += 1
    return out
SPELL_AFFECT_RE = re.compile(
    r"^(?:"
    r"(?:You utter|.+?\s+utters) the words,\s*['\"].+?['\"]\.?|"
    r"You feel (?:righteous|less protected|calmer|more armored|a warm glow.*|your .+ (?:increase|decrease|fade)|someone protecting you.*|better|invigorated|healed)\.?|"
    r"You are surrounded by (?:a |an ).+ aura\.|"
    r"A warm feeling fills your body\.|"
    r"A (?:white|blue|red|golden|translucent|shimmering) (?:aura|shield|glow|mist) .+|"
    r"(?:Your|The)\s+.+?\s+(?:wears\s+off|fades\s+away)\.?|"
    r"(?:The )?(?:magic|spell|aura|glow) (?:around you |on you )?fades(?: away)?\.|"
    r"Spell:\s*['\"].+?['\"].*|"
    r"You are affected by:\s*$|"
    r"No affects\.|"
    r"You glow with a .+ light\.|"
    r"Your skin turns (?:to stone|hard as bark)\.|"
    r"Your eyes tingle\."
    r")$",
    re.IGNORECASE,
)
HELP_TEXT_RE = re.compile(
    r"^(?:"
    r"Syntax:\s*.+|"
    r"See also:\s*.+|"
    r"[-=+*~]{5,}|"
    r"\+[-=]{4,}\+|"
    r"No help on ['\"].+?['\"]\.?|"
    r"Related(?:\s+topics)?:\s*.+"
    r")$",
    re.IGNORECASE,
)
COMMAND_FAILURE_LINE_RE = re.compile(
    r"^(?:"
    r"You do not see that here\.|"
    r"You don't see .+|"
    r"You do not have that item\.|"
    r"You (?:cannot|can't) (?:wear|wield|hold|use) .+|"
    r"Alas, you cannot go that way\.|"
    r"You cannot go that way\.|"
    r"Nothing happens\.|"
    r"Huh\?"
    r")$",
    re.IGNORECASE,
)
MOB_BENIGN_PRESENCE_RE = re.compile(
    r"^(.+?) (?:stands here,?\s+ready to attack|is sneaking around here|is here(?: forging weapons and armor)?)\.$",
    re.IGNORECASE,
)
CONTAINER_HEADER_RE = re.compile(r"^(.+?)\s+contains:\s*$", re.IGNORECASE)
CONTAINER_ITEM_RE = re.compile(r"^\(\s*(\d+)\s*\)\s+(.+)$")
CONDITION_RE = re.compile(
    r"^(.+?) ("
    r"is in perfect health|"
    r"is in excellent condition|"
    r"has a few scratches|"
    r"is slightly scratched|"
    r"has some small wounds and bruises|"
    r"has some cuts|"
    r"has quite a few wounds|"
    r"has some big nasty wounds and scratches|"
    r"looks pretty hurt|"
    r"is in awful condition|"
    r"is bleeding profusely|"
    r"is DYING|"
    r"is incapacitated|"
    r"is mortally wounded|"
    r"is stunned"
    r")\.$"
)
FLEE_SUCCESS_RE = re.compile(
    r"^You flee(?: head over heels)?(?: from combat)?!(?:\s+You lose (\d+) experience points\.)?$",
    re.IGNORECASE,
)
FLEE_LOST_XP_RE = re.compile(r"^You lost (\d+) exps?!$", re.IGNORECASE)

_RESOURCE_LABEL_MAP = {
    "m": "mana",
    "mana": "mana",
    "bp": "bp",
    "blood": "bp",
    "psi": "psi",
}


def normalize_resource_label(label: str) -> str:
    low = label.strip().lower()
    return _RESOURCE_LABEL_MAP.get(low, low)


def _bot_prompt_resource_fields(m: re.Match[str]) -> dict[str, Any]:
    res1_cur = int(m.group(3))
    res1_max = int(m.group(4))
    res1_type = normalize_resource_label(m.group(5))
    bp_cur = int(m.group(6))
    bp_max = int(m.group(7))
    res2_type = normalize_resource_label(m.group(8))
    if res1_type == "bp":
        resource_type = "bp"
        resource_cur = res1_cur
        resource_max = res1_max
        if bp_cur == 0 and bp_max == 0:
            bp_cur = res1_cur
            bp_max = res1_max
    elif res2_type == "bp" and (bp_max > 0 or bp_cur > 0):
        resource_type = "bp"
        resource_cur = bp_cur
        resource_max = bp_max
    else:
        resource_type = res1_type
        resource_cur = res1_cur
        resource_max = res1_max
    return {
        "mana_cur": res1_cur,
        "mana_max": res1_max,
        "bp_cur": bp_cur,
        "bp_max": bp_max,
        "resource_type": resource_type,
        "resource_cur": resource_cur,
        "resource_max": resource_max,
    }


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text).replace("\r", "")


def is_pager_prompt(text: str) -> bool:
    """True when text is a MUD pagination/more prompt rather than a command-ready prompt."""
    clean = strip_ansi(text).strip()
    if not clean:
        return False
    return bool(PAGER_PROMPT_RE.search(clean))


def looks_like_prompt(text: str) -> bool:
    """True if a line has prompt-like framing ([ or < ... hp ... mv ... > / ] >)."""
    clean = strip_ansi(text).strip()
    if not clean or is_pager_prompt(clean):
        return False
    if "%" in clean:
        return False
    if not (clean.startswith("[") or clean.startswith("<")):
        return False
    if not (clean.endswith(">") or clean.endswith("] >") or clean.endswith("]>")):
        return False
    low = clean.lower()
    return ("hp" in low) and ("mv" in low)


def extract_keywords(keyword_str: str) -> list[str]:
    tokens: list[str] = []
    for m in KEYWORD_TOKEN_RE.finditer(keyword_str):
        tokens.append(m.group(1) if m.group(1) is not None else m.group(2))
    return tokens


def parse_hlist_block(lines: list[str]) -> tuple[Optional[tuple[int, int]], list[dict[str, Any]], list[str]]:
    level_range: Optional[tuple[int, int]] = None
    entries: list[dict[str, Any]] = []
    unknown: list[str] = []
    pending: Optional[dict[str, Any]] = None

    def flush() -> None:
        nonlocal pending
        if pending is None:
            return
        kw_raw = " ".join(pending["parts"]).strip()
        tokens = extract_keywords(kw_raw)
        if tokens:
            entries.append(
                {
                    "min_level": pending["min_level"],
                    "primary_keyword": tokens[0],
                    "aliases": tokens,
                    "keywords_raw": kw_raw,
                }
            )
        pending = None

    for raw in lines:
        s = strip_ansi(raw).rstrip()
        if not s.strip():
            continue
        m_hdr = HLIST_HEADER_RE.match(s.strip())
        if m_hdr:
            flush()
            level_range = (int(m_hdr.group(1)), int(m_hdr.group(2)))
            continue
        if HLIST_FOOTER_RE.match(s.strip()):
            flush()
            continue
        m_entry = HLIST_ENTRY_START_RE.match(s)
        if m_entry:
            flush()
            pending = {
                "min_level": int(m_entry.group(1)),
                "parts": [m_entry.group(2).strip()],
            }
            continue
        if pending is not None:
            pending["parts"].append(s.strip())
        else:
            unknown.append(s.strip())

    flush()
    return level_range, entries, unknown


def parse_slist_block(class_name: str, lines: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    plain_lines = [strip_ansi(l).strip() for l in lines if strip_ansi(l).strip()]
    joined = " ".join(plain_lines)
    entries: list[dict[str, Any]] = []
    matched_spans: list[tuple[int, int]] = []

    for m in SLIST_ENTRY_RE.finditer(joined):
        matched_spans.append((m.start(), m.end()))
        entries.append(
            {
                "class": class_name,
                "type": m.group(1),
                "level": int(m.group(2)),
                "name": m.group(3).strip(),
                "adept_pct": int(m.group(4)),
            }
        )

    if not entries:
        return [], plain_lines

    unknown: list[str] = []
    cursor = 0
    for start, end in matched_spans:
        chunk = joined[cursor:start].strip()
        if chunk:
            unknown.append(chunk)
        cursor = end
    tail = joined[cursor:].strip()
    if tail:
        unknown.append(tail)

    return entries, unknown


def parse_help_class_block(lines: list[str]) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    seen_names: set[str] = set()
    for raw in lines:
        s = strip_ansi(raw)
        for m in re.finditer(r"(?:^|\s)(\d{1,2})\s+([A-Za-z][A-Za-z\-']+)", s):
            idx = int(m.group(1))
            name = m.group(2).strip()
            if 0 <= idx <= 12 and name.lower() not in seen_names:
                seen_names.add(name.lower())
                found.append((idx, name))
    return found


def parse_socials_headers(lines: list[str]) -> tuple[list[str], list[str]]:
    socials: list[str] = []
    unknown: list[str] = []
    for raw in lines:
        s = strip_ansi(raw).strip()
        if not s:
            continue
        tokens = s.split()
        if tokens and all(re.match(r"^[a-z][a-z0-9_-]{1,20}$", t) for t in tokens):
            socials.extend(tokens)
        else:
            unknown.append(s)
    return socials, unknown


_CMD_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]{0,20}$")
_CMD_PROSE_PREFIXES = (
    "help text for",
    "help for",
    "no help",
    "you cannot",
    "you can't",
    "you aren't",
    "you don't",
    "commands available",
    "available commands",
    "see also",
    "type ",
    "use ",
    "note:",
    "syntax:",
    "immortal",
    "sorry",
    "there are",
    "total commands",
)
_CMD_CATEGORY_BRACKET_RE = re.compile(r"^[\[\-=*\s]+([A-Za-z][A-Za-z0-9 &/_-]{1,35})[\]\-=*\s]+$")
_CMD_CATEGORY_COLON_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 &/_-]{1,35}):\s*(.*)$")
_CMD_LVL_PAIR_RE = re.compile(r"(?:^|\s)[\[(]?\s*(\d{1,3})\s*[\])]\s*([a-z][a-z0-9_-]{0,20})(?=\s|$)")


def parse_commands_output(lines: list[str]) -> list[dict[str, Any]]:
    """Parse SMAUG/DoD `commands` output into [{command_name, category, min_level}]."""
    seen: dict[str, dict[str, Any]] = {}
    current_category: Optional[str] = None

    for raw in lines:
        s = strip_ansi(raw).strip()
        if not s or set(s) <= set("-=_*+| "):
            continue
        low = s.lower()
        if any(low.startswith(p) for p in _CMD_PROSE_PREFIXES):
            continue

        # Check section headers like `[Movement]` or `--- Combat ---`
        m_cat = _CMD_CATEGORY_BRACKET_RE.match(s)
        if m_cat and not re.search(r"\d", m_cat.group(1)):
            current_category = m_cat.group(1).strip().lower()
            continue

        # Check `Category: cmd1 cmd2` or `Category:`
        m_colon = _CMD_CATEGORY_COLON_RE.match(s)
        if m_colon:
            current_category = m_colon.group(1).strip().lower()
            rest = m_colon.group(2).strip()
            if not rest:
                continue
            s = rest
            low = s.lower()

        # Skip English prose sentences (capitalized multi-word sentence ending in punctuation)
        if (" " in s and s[-1] in ".!?" and (s[0].isupper() or len(s.split()) >= 5)):
            continue

        # Try level-annotated entries like `(1) north  (1) south` or `[10] recall`
        lvl_pairs = list(_CMD_LVL_PAIR_RE.finditer(s))
        if lvl_pairs:
            for m_pair in lvl_pairs:
                lvl = int(m_pair.group(1))
                cmd = m_pair.group(2).strip().lower()
                if _CMD_TOKEN_RE.match(cmd):
                    if cmd not in seen:
                        seen[cmd] = {
                            "command_name": cmd,
                            "category": current_category,
                            "min_level": lvl,
                        }
            continue

        # Multi-column plain command table: extract valid command tokens even if row contains
        # single-char SMAUG shortcuts (', ., ;) or concatenated zclient tokens, while still
        # rejecting ordinary prose lines.
        raw_tokens = [t.rstrip(",") for t in s.split() if t.rstrip(",")]
        shorthand_cmds = {"'", ",", ".", ";", ":", "?"}
        valid_cmds = [t for t in raw_tokens if _CMD_TOKEN_RE.match(t)]
        if (
            raw_tokens
            and valid_cmds
            and not any(t.endswith((".", "!", "?")) and len(t) > 2 for t in raw_tokens)
            and (
                all(_CMD_TOKEN_RE.match(t) or t in shorthand_cmds for t in raw_tokens)
                or (
                    re.search(r"\s{2,}", s)
                    and len(valid_cmds) >= max(1, len(raw_tokens) - 2)
                    and all(t == t.lower() for t in raw_tokens)
                )
            )
        ):
            for cmd in valid_cmds:
                if cmd not in seen:
                    seen[cmd] = {
                        "command_name": cmd,
                        "category": current_category,
                        "min_level": None,
                    }

    return list(seen.values())


def parse_container_contents(lines: list[str]) -> dict[str, Any]:
    """Parse `look in <container>` output (`a chest of armor contains:` + `(N) item`)."""
    container_name: Optional[str] = None
    items: list[dict[str, Any]] = []
    unknown: list[str] = []
    for raw in lines:
        s = strip_ansi(raw).strip()
        if not s:
            continue
        m_hdr = CONTAINER_HEADER_RE.match(s)
        if m_hdr:
            container_name = m_hdr.group(1).strip()
            continue
        m_item = CONTAINER_ITEM_RE.match(s)
        if m_item:
            items.append({"count": int(m_item.group(1)), "name": m_item.group(2).strip()})
            continue
        if s.lower() == "nothing.":
            continue
        unknown.append(s)
    return {"container": container_name, "items": items, "unknown": unknown}


def strip_item_flags(raw_name: str) -> tuple[str, list[str]]:
    """Strip SMAUG item tags like (Magical), (Glowing), (Humming), (Invis) and return (clean_name, flags)."""
    s = strip_ansi(raw_name).strip()
    flags: list[str] = []
    for m in ITEM_FLAG_TAG_RE.finditer(s):
        tag = m.group(1).strip()
        if tag not in flags:
            flags.append(tag)
    clean = ITEM_FLAG_TAG_RE.sub("", s)
    clean = re.sub(r"\s{2,}", " ", clean).strip()
    return clean, flags


def parse_corpse_contents(lines: list[str]) -> dict[str, Any]:
    """Parse single-line or multi-line `The corpse of <mob> holds:` blocks."""
    corpse_of: Optional[str] = None
    items: list[dict[str, Any]] = []
    for raw in lines:
        s = strip_ansi(raw).strip()
        if not s:
            continue
        m_hdr = CORPSE_HEADER_ONLY_RE.match(s)
        if m_hdr:
            corpse_of = m_hdr.group(1).strip()
            continue
        m_one = CORPSE_HOLDS_RE.match(s)
        if m_one:
            corpse_of = m_one.group(1).strip()
            for part in [p.strip() for p in m_one.group(2).split(",") if p.strip()]:
                if part.lower().rstrip(".") == "nothing":
                    continue
                clean, flags = strip_item_flags(part)
                items.append({"raw": part, "name": clean, "flags": flags})
            continue
        if corpse_of is not None:
            if s.lower().rstrip(".") == "nothing":
                continue
            clean, flags = strip_item_flags(s)
            if clean:
                items.append({"raw": s, "name": clean, "flags": flags})
    return {"corpse_of": corpse_of, "items": items}


def parse_mob_equipment_lines(lines: list[str]) -> list[dict[str, Any]]:
    """Parse `<worn on ...>  (Magical) item name` lines from `look <mob>`."""
    slots: list[dict[str, Any]] = []
    for raw in lines:
        s = strip_ansi(raw).strip()
        if not s:
            continue
        m = MOB_LOOK_EQUIP_RE.match(s)
        if not m:
            continue
        slot_desc = m.group(1).strip()
        raw_item = m.group(2).strip()
        clean_name, flags = strip_item_flags(raw_item)
        slots.append(
            {
                "slot_desc": slot_desc,
                "raw_item": raw_item,
                "name": clean_name,
                "flags": flags,
            }
        )
    return slots


_GAIN_SLASH_RE = re.compile(
    r"(\d+)\s*/\s*(\d+)\s*(hit\s*points?|hp|mana|psi|blood|bp|m|move(?:ment)?|mv|prac(?:tices?)?|train(?:s)?)\b",
    re.IGNORECASE,
)
_GAIN_PLAIN_RE = re.compile(
    r"(\d+)\s+(hit\s*points?|hp|mana|psi|blood|bp|move(?:ment)?|mv|practice\s+(?:sessions?|points?)|practices?|prac|train(?:ing)?\s+(?:sessions?|points?)|trains?)\b",
    re.IGNORECASE,
)


def parse_level_gain_text(text: str) -> dict[str, Any]:
    """Parse SMAUG/DoD level-up stat, resource, practice, and train gain lines."""
    out: dict[str, Any] = {}
    cleaned = strip_ansi(text).strip()
    consumed_spans: list[tuple[int, int]] = []

    for m in _GAIN_SLASH_RE.finditer(cleaned):
        consumed_spans.append(m.span())
        gain_val = int(m.group(1))
        total_val = int(m.group(2))
        tok = m.group(3).strip().lower()
        if tok.startswith(("hp", "hit")):
            out["hp_gain"] = gain_val
            out["hp_max"] = total_val
        elif tok in ("m", "mana"):
            out["resource_type"] = "mana"
            out["resource_gain"] = gain_val
            out["resource_max"] = total_val
        elif tok == "psi":
            out["resource_type"] = "psi"
            out["resource_gain"] = gain_val
            out["resource_max"] = total_val
        elif tok in ("bp", "blood"):
            out["resource_type"] = "bp"
            out["resource_gain"] = gain_val
            out["resource_max"] = total_val
        elif tok.startswith(("mv", "move")):
            out["mv_gain"] = gain_val
            out["mv_max"] = total_val
        elif tok.startswith("prac"):
            out["practices_gain"] = gain_val
            out["practice_points"] = total_val
        elif tok.startswith("train"):
            out["trains_gain"] = gain_val
            out["train_points"] = total_val

    def _inside_slash(span: tuple[int, int]) -> bool:
        return any(s <= span[0] and span[1] <= e for s, e in consumed_spans)

    for m in _GAIN_PLAIN_RE.finditer(cleaned):
        if _inside_slash(m.span()):
            continue
        val = int(m.group(1))
        tok = m.group(2).strip().lower()
        if tok.startswith(("hp", "hit")) and "hp_gain" not in out:
            out["hp_gain"] = val
        elif tok == "mana" and "resource_gain" not in out:
            out["resource_type"] = "mana"
            out["resource_gain"] = val
        elif tok == "psi" and "resource_gain" not in out:
            out["resource_type"] = "psi"
            out["resource_gain"] = val
        elif tok in ("bp", "blood") and "resource_gain" not in out:
            out["resource_type"] = "bp"
            out["resource_gain"] = val
        elif tok.startswith(("mv", "move")) and "mv_gain" not in out:
            out["mv_gain"] = val
        elif tok.startswith("prac") and "practices_gain" not in out:
            out["practices_gain"] = val
        elif tok.startswith("train") and "trains_gain" not in out:
            out["trains_gain"] = val

    return out


@dataclass
class ParsedEvent:
    kind: str
    plain: str
    raw_ansi: str
    data: dict[str, Any] = field(default_factory=dict)


class StreamParser:
    def __init__(self) -> None:
        self.mode: str = "normal"
        self.hlist_range: Optional[tuple[int, int]] = None
        self._hlist_pending: Optional[dict[str, Any]] = None
        self._slist_class: Optional[str] = None
        self._slist_buffer: str = ""
        self._corpse_pending: Optional[dict[str, Any]] = None

    def set_slist_context(self, class_name: str) -> None:
        self.flush_pending()
        self.mode = "slist"
        self._slist_class = class_name
        self._slist_buffer = ""

    def flush_pending(self) -> list[ParsedEvent]:
        events: list[ParsedEvent] = []
        if self._corpse_pending is not None:
            cp = self._corpse_pending
            self._corpse_pending = None
            items_list = cp["items"]
            events.append(
                ParsedEvent(
                    kind="combat_corpse_contents",
                    plain=cp["header"],
                    raw_ansi=cp["raw_ansi"],
                    data={
                        "corpse_of": cp["corpse_of"],
                        "contents": ", ".join(items_list),
                        "items": items_list,
                    },
                )
            )
            if self.mode == "corpse":
                self.mode = "normal"
        if self._hlist_pending is not None:
            kw_str = " ".join(self._hlist_pending["parts"]).strip()
            tokens = extract_keywords(kw_str)
            events.append(
                ParsedEvent(
                    kind="hlist_entry",
                    plain=kw_str,
                    raw_ansi=self._hlist_pending["raw_ansi"],
                    data={
                        "min_level": self._hlist_pending["min_level"],
                        "keywords": kw_str,
                        "primary_keyword": tokens[0] if tokens else kw_str,
                        "keyword_list": tokens,
                        "range": self.hlist_range,
                    },
                )
            )
            self._hlist_pending = None
        if self._slist_buffer.strip():
            events.extend(self._drain_slist_buffer(force=True))
        return events

    def _drain_slist_buffer(self, force: bool = False) -> list[ParsedEvent]:
        events: list[ParsedEvent] = []
        matches = list(SLIST_ENTRY_RE.finditer(self._slist_buffer))
        if not matches:
            if force and self._slist_buffer.strip():
                leftover = self._slist_buffer.strip()
                self._slist_buffer = ""
                events.append(
                    ParsedEvent(
                        kind="unknown",
                        plain=leftover,
                        raw_ansi=leftover,
                        data={"reason": "unparsed_slist_fragment"},
                    )
                )
            return events

        consumed_end = 0
        for idx, m in enumerate(matches):
            is_last = idx == len(matches) - 1
            if is_last and not force and not self._slist_buffer.rstrip().endswith(")"):
                break
            events.append(
                ParsedEvent(
                    kind="slist_entry",
                    plain=m.group(0),
                    raw_ansi=m.group(0),
                    data={
                        "class_name": self._slist_class or "Unknown",
                        "entry_type": m.group(1),
                        "min_level": int(m.group(2)),
                        "name": m.group(3).strip(),
                        "learned_pct": int(m.group(4)),
                    },
                )
            )
            consumed_end = m.end()

        self._slist_buffer = self._slist_buffer[consumed_end:].lstrip()
        return events

    def try_parse_prompt(self, plain: str, raw_ansi: str) -> Optional[ParsedEvent]:
        s = plain.strip()

        m = BOT_PROMPT_RE.match(s)
        if m:
            tail = (m.group(15) or "").strip()
            data: dict[str, Any] = {
                "format": "bot_standard",
                "in_combat": False,
                "hp_cur": int(m.group(1)),
                "hp_max": int(m.group(2)),
                **_bot_prompt_resource_fields(m),
                "mv_cur": int(m.group(9)),
                "mv_max": int(m.group(10)),
                "alignment": int(m.group(11)),
                "xp_cur": int(m.group(12)),
                "xp_needed": int(m.group(13)),
                "time_of_day": m.group(14),
            }
            if tail:
                m_room = re.search(r"\bRoom:\s*<#(\d+)>", tail, re.IGNORECASE)
                if m_room:
                    data["room_vnum"] = int(m_room.group(1))
                m_style = re.search(r"\bStyle:([^\s>\]]+)", tail, re.IGNORECASE)
                if m_style:
                    data["combat_style"] = m_style.group(1).strip()
                m_flags = re.search(r"\bFlags:([^\s>\]]+)", tail, re.IGNORECASE)
                if m_flags:
                    data["stealth_flags"] = m_flags.group(1).strip()
            return ParsedEvent(
                kind="prompt_standard",
                plain=s,
                raw_ansi=raw_ansi,
                data=data,
            )

        m = BOT_FPROMPT_RE.match(s)
        if m:
            tail = (m.group(15) or "").strip()
            opp_cond = ""
            m_opp = re.search(
                r"\bOpp:(.*?)(?=\s+(?:Room:|Style:|Flags:)|$)",
                tail,
                re.IGNORECASE,
            )
            if m_opp:
                opp_cond = m_opp.group(1).strip()
            data_f: dict[str, Any] = {
                "format": "bot_combat",
                "in_combat": True,
                "hp_cur": int(m.group(1)),
                "hp_max": int(m.group(2)),
                **_bot_prompt_resource_fields(m),
                "mv_cur": int(m.group(9)),
                "mv_max": int(m.group(10)),
                "alignment": int(m.group(11)),
                "xp_cur": int(m.group(12)),
                "xp_needed": int(m.group(13)),
                "time_of_day": m.group(14),
                "opponent_condition": opp_cond,
            }
            if tail:
                m_room = re.search(r"\bRoom:\s*<#(\d+)>", tail, re.IGNORECASE)
                if m_room:
                    data_f["room_vnum"] = int(m_room.group(1))
                m_style = re.search(r"\bStyle:([^\s>\]]+)", tail, re.IGNORECASE)
                if m_style:
                    data_f["combat_style"] = m_style.group(1).strip()
                m_flags = re.search(r"\bFlags:([^\s>\]]+)", tail, re.IGNORECASE)
                if m_flags:
                    data_f["stealth_flags"] = m_flags.group(1).strip()
            return ParsedEvent(
                kind="prompt_combat",
                plain=s,
                raw_ansi=raw_ansi,
                data=data_f,
            )

        m = NORMAL_PROMPT_RE.match(s)
        if m:
            return ParsedEvent(
                kind="prompt_standard",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "format": "default_normal",
                    "in_combat": False,
                    "hp_cur": int(m.group(1)),
                    "hp_max": int(m.group(2)),
                    "resource_cur": int(m.group(3)),
                    "resource_max": int(m.group(4)),
                    "resource_type": normalize_resource_label(m.group(5)),
                    "mv_cur": int(m.group(6)),
                    "mv_max": int(m.group(7)),
                    "room_vnum": int(m.group(8)),
                },
            )

        m = COMBAT_PROMPT_RE.match(s)
        if m:
            return ParsedEvent(
                kind="prompt_combat",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "format": "default_combat",
                    "in_combat": True,
                    "hp_cur": int(m.group(1)),
                    "hp_max": int(m.group(2)),
                    "resource_cur": int(m.group(3)),
                    "resource_max": int(m.group(4)),
                    "resource_type": normalize_resource_label(m.group(5)),
                    "mv_cur": int(m.group(6)),
                    "xp_cur": int(m.group(7)),
                    "xp_needed": int(m.group(8)),
                    "alignment": int(m.group(9)),
                    "time_of_day": m.group(10),
                },
            )

        m = STARTER_PROMPT_RE.match(s)
        if m:
            data: dict[str, Any] = {
                "format": "starter_normal",
                "in_combat": False,
                "hp_cur": int(m.group(1)),
                "resource_cur": int(m.group(3)),
                "resource_type": normalize_resource_label(m.group(5)),
                "mv_cur": int(m.group(6)),
                "time_of_day": m.group(8).strip(),
            }
            if m.group(2) is not None:
                data["hp_max"] = int(m.group(2))
            if m.group(4) is not None:
                data["resource_max"] = int(m.group(4))
            if m.group(7) is not None:
                data["mv_max"] = int(m.group(7))
            return ParsedEvent(
                kind="prompt_standard",
                plain=s,
                raw_ansi=raw_ansi,
                data=data,
            )

        return None

    def feed_line(self, raw_ansi: str, is_prompt_hint: bool = False) -> list[ParsedEvent]:
        plain = strip_ansi(raw_ansi)
        stripped = plain.strip()

        prompt_evt = self.try_parse_prompt(plain, raw_ansi)
        if prompt_evt is not None:
            flushed = self.flush_pending()
            self.mode = "normal"
            return flushed + [prompt_evt]

        if not stripped:
            if self.mode == "corpse" and self._corpse_pending is not None:
                flushed = self.flush_pending()
                return flushed
            return []

        if self.mode == "corpse" and self._corpse_pending is not None:
            is_indented = raw_ansi.startswith((" ", "\t")) or plain.startswith((" ", "\t"))
            looks_like_other_event = (
                CORPSE_HEADER_ONLY_RE.match(stripped) is not None
                or CORPSE_LOOT_COIN_RE.match(stripped) is not None
                or CORPSE_LOOT_ITEM_RE.match(stripped) is not None
                or MOB_DEAD_RE.match(stripped) is not None
                or XP_RE.match(stripped) is not None
                or BODY_PART_RE.match(stripped) is not None
                or EXITS_DISPLAY_RE.match(stripped) is not None
                or COMMAND_FAILURE_LINE_RE.match(stripped) is not None
            )
            if not looks_like_other_event and (
                is_indented
                or stripped.lower().rstrip(".") == "nothing"
                or stripped.startswith("(")
                or re.match(r"^(?:a|an|the|some)\s+", stripped, re.IGNORECASE)
                or re.match(r"^\(\s*\d+\s*\)\s+", stripped)
            ):
                if stripped.lower().rstrip(".") != "nothing":
                    # Handle optional SMAUG quantity prefix "( 2) item"
                    m_qty = re.match(r"^\(\s*(\d+)\s*\)\s+(.+)$", stripped)
                    item_txt = m_qty.group(2).strip() if m_qty else stripped
                    qty = int(m_qty.group(1)) if m_qty else 1
                    for _ in range(max(1, min(qty, 10))):
                        self._corpse_pending["items"].append(item_txt)
                self._corpse_pending["raw_ansi"] += "\n" + raw_ansi
                return []
            flushed = self.flush_pending()
            # Fall through to parse this line normally after flushing corpse
        else:
            flushed = []

        m_corpse_hdr = CORPSE_HEADER_ONLY_RE.match(stripped)
        if m_corpse_hdr:
            flushed.extend(self.flush_pending())
            self.mode = "corpse"
            self._corpse_pending = {
                "corpse_of": m_corpse_hdr.group(1).strip(),
                "header": stripped,
                "raw_ansi": raw_ansi,
                "items": [],
            }
            return flushed

        m_hlist = HLIST_HEADER_RE.match(stripped)
        if m_hlist:
            flushed = self.flush_pending()
            self.mode = "hlist"
            self.hlist_range = (int(m_hlist.group(1)), int(m_hlist.group(2)))
            return flushed + [
                ParsedEvent(
                    kind="hlist_header",
                    plain=stripped,
                    raw_ansi=raw_ansi,
                    data={"low_level": int(m_hlist.group(1)), "high_level": int(m_hlist.group(2))},
                )
            ]

        if self.mode == "hlist":
            if HLIST_FOOTER_RE.match(stripped):
                flushed = self.flush_pending()
                self.mode = "normal"
                return flushed
            if SLIST_ENTRY_RE.search(stripped):
                flushed = self.flush_pending()
                self.mode = "slist"
                self._slist_buffer = (self._slist_buffer + " " + stripped).strip()
                return flushed + self._drain_slist_buffer(force=False)
            m_entry = HLIST_ENTRY_START_RE.match(plain)
            if m_entry:
                flushed = self.flush_pending()
                self._hlist_pending = {
                    "min_level": int(m_entry.group(1)),
                    "parts": [m_entry.group(2).strip()],
                    "raw_ansi": raw_ansi,
                }
                return flushed
            elif self._hlist_pending is not None:
                self._hlist_pending["parts"].append(stripped)
                self._hlist_pending["raw_ansi"] += "\n" + raw_ansi
                return []

        if self.mode == "slist":
            if self._slist_buffer or SLIST_ENTRY_RE.search(stripped):
                self._slist_buffer = (self._slist_buffer + " " + stripped).strip()
                evts = self._drain_slist_buffer(force=False)
                if not self._slist_buffer:
                    self.mode = "normal"
                return evts
            self.mode = "normal"

        if SLIST_ENTRY_RE.search(stripped):
            self.mode = "slist"
            self._slist_buffer = stripped
            evts = self._drain_slist_buffer(force=False)
            if not self._slist_buffer:
                self.mode = "normal"
            return evts

        if stripped in HUNGER_LINES or HUNGER_RE.search(stripped):
            sev = HUNGER_LINES.get(stripped, 3 if "starv" in stripped.lower() else 2)
            return flushed + [
                ParsedEvent(
                    kind="hunger",
                    plain=stripped,
                    raw_ansi=raw_ansi,
                    data={"severity": sev},
                )
            ]

        if stripped in THIRST_LINES or THIRST_RE.search(stripped):
            sev = THIRST_LINES.get(stripped, 3 if "dying" in stripped.lower() else 2)
            return flushed + [
                ParsedEvent(
                    kind="thirst",
                    plain=stripped,
                    raw_ansi=raw_ansi,
                    data={"severity": sev},
                )
            ]

        combat_evt = self._try_parse_combat_or_world(stripped, raw_ansi)
        if combat_evt is not None:
            return flushed + [combat_evt]

        return flushed + [
            ParsedEvent(
                kind="unknown",
                plain=stripped,
                raw_ansi=raw_ansi,
                data={"is_prompt_hint": is_prompt_hint},
            )
        ]

    @staticmethod
    def _verb_severity_tier(verb: str) -> Optional[int]:
        clean_v = re.sub(r"[*\s]+", " ", str(verb or "")).strip().lower()
        return SMAUG_DAMAGE_SEVERITY.get(clean_v)

    @staticmethod
    def _opt_int_from_groups(*vals: Any) -> Optional[int]:
        for v in vals:
            if v is not None and str(v).isdigit():
                return int(v)
        return None

    def _try_parse_combat_or_world(self, s: str, raw_ansi: str) -> Optional[ParsedEvent]:
        m_lvl = LEVEL_UP_RE.match(s)
        if m_lvl:
            lvl_num = m_lvl.group(1) or m_lvl.group(2)
            lvl_data: dict[str, Any] = {"raised": True}
            if lvl_num:
                lvl_data["level"] = int(lvl_num)
            trailing = (m_lvl.group(3) or "").strip()
            if trailing:
                lvl_data.update(parse_level_gain_text(trailing))
            return ParsedEvent(kind="level_up", plain=s, raw_ansi=raw_ansi, data=lvl_data)

        if LEVEL_GAIN_RE.match(s):
            g_data = parse_level_gain_text(s)
            if g_data:
                return ParsedEvent(kind="level_up_gains", plain=s, raw_ansi=raw_ansi, data=g_data)

        if PLAYER_DEATH_RE.match(s):
            return ParsedEvent(
                kind="combat_death",
                plain=s,
                raw_ansi=raw_ansi,
                data={"category": "combat_termination", "termination": "death", "target": "player"},
            )

        m = MOB_DEAD_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_kill",
                plain=s,
                raw_ansi=raw_ansi,
                data={"category": "combat_termination", "termination": "kill", "target": m.group(1)},
            )

        m = XP_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_xp",
                plain=s,
                raw_ansi=raw_ansi,
                data={"category": "combat_termination", "termination": "xp", "xp": int(m.group(1))},
            )

        m = CORPSE_LOOT_COIN_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_loot_coin",
                plain=s,
                raw_ansi=raw_ansi,
                data={"amount": int(m.group(1)), "currency": m.group(2).lower(), "corpse_of": m.group(3).strip()},
            )

        m = CORPSE_LOOT_ITEM_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_loot_item",
                plain=s,
                raw_ansi=raw_ansi,
                data={"item_name": m.group(1).strip(), "corpse_of": m.group(2).strip()},
            )

        m = BODY_PART_RE.match(s)
        if m:
            mob_nm = (m.group(1) or m.group(3) or "").strip()
            part_nm = (m.group(2) or m.group(4) or "").strip().lower()
            return ParsedEvent(
                kind="body_part",
                plain=s,
                raw_ansi=raw_ansi,
                data={"mob_name": mob_nm, "body_part": part_nm},
            )

        m = CORPSE_HOLDS_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_corpse_contents",
                plain=s,
                raw_ansi=raw_ansi,
                data={"corpse_of": m.group(1).strip(), "contents": m.group(2).strip()},
            )

        m = AVOIDANCE_RE.match(s)
        if m:
            act = m.group(1).lower()
            return ParsedEvent(
                kind="combat_avoidance",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": act,
                    "action": act,
                    "attacker": m.group(2).strip(),
                    "target": "player",
                    "attack": m.group(3).strip(),
                    "direction": "incoming",
                },
            )

        m = AVOIDANCE_SHIELD_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_avoidance",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "block",
                    "action": "block",
                    "attacker": m.group(2).strip(),
                    "target": "player",
                    "attack": m.group(3).strip(),
                    "verb": m.group(1).strip().lower(),
                    "direction": "incoming",
                },
            )

        m = OUTGOING_AVOIDANCE_RE.match(s)
        if m:
            raw_v = m.group(2).strip().lower()
            canon_act = "dodge" if raw_v.startswith("dodge") else ("parry" if raw_v.startswith("parr") else "block")
            defender = m.group(1).strip()
            return ParsedEvent(
                kind="combat_avoidance",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": canon_act,
                    "action": canon_act,
                    "attacker": "player",
                    "defender": defender,
                    "target": defender,
                    "attack": m.group(3).strip(),
                    "verb": raw_v,
                    "direction": "outgoing",
                },
            )

        m = OUTGOING_MISS_RE.match(s)
        if m:
            tgt = (m.group(1) or m.group(3) or "").strip()
            atk = m.group(2).strip() if m.group(2) else "attack"
            return ParsedEvent(
                kind="combat_miss",
                plain=s,
                raw_ansi=raw_ansi,
                data={"category": "miss", "actor": "player", "target": tgt, "attack": atk, "direction": "outgoing"},
            )

        m = INCOMING_MISS_RE.match(s)
        if m:
            actor = (m.group(1) or m.group(3) or m.group(4) or "").strip()
            atk = m.group(2).strip() if m.group(2) else "attack"
            return ParsedEvent(
                kind="combat_miss",
                plain=s,
                raw_ansi=raw_ansi,
                data={"category": "miss", "actor": actor, "target": "player", "attack": atk, "direction": "incoming"},
            )

        m = FLEE_SUCCESS_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_flee",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "combat_termination",
                    "termination": "flee",
                    "xp_lost": int(m.group(1)) if m.group(1) else 0,
                },
            )

        m = FLEE_LOST_XP_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_flee_xp",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "combat_termination",
                    "termination": "flee_xp",
                    "xp_lost": int(m.group(1)),
                },
            )

        m = CONDITION_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_condition",
                plain=s,
                raw_ansi=raw_ansi,
                data={"target": m.group(1), "condition": m.group(2)},
            )

        m = MOB_ARRIVAL_RE.match(s)
        if m:
            dir_val = m.group(2) or m.group(3) or m.group(4) or m.group(5) or ""
            return ParsedEvent(
                kind="combat_arrival",
                plain=s,
                raw_ansi=raw_ansi,
                data={"mob": m.group(1).strip(), "direction": dir_val.lower()},
            )

        m = MOB_DEPARTURE_RE.match(s)
        if m:
            return ParsedEvent(
                kind="mob_departure",
                plain=s,
                raw_ansi=raw_ansi,
                data={"mob": m.group(1).strip(), "direction": m.group(2).lower()},
            )

        m = MOB_GREETING_RE.match(s)
        if m:
            return ParsedEvent(
                kind="mob_greeting",
                plain=s,
                raw_ansi=raw_ansi,
                data={"mob": m.group(1).strip()},
            )

        m = MOB_TELL_RE.match(s)
        if m:
            return ParsedEvent(
                kind="mob_tell",
                plain=s,
                raw_ansi=raw_ansi,
                data={"speaker": m.group(1).strip(), "message": m.group(2).strip()},
            )

        m_exits = EXITS_DISPLAY_RE.match(s)
        if m_exits:
            return ParsedEvent(
                kind="room_exits",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "exits_raw": s,
                    "exits": parse_exit_tokens(m_exits.group(1)),
                },
            )

        m = COMBAT_DOT_RE.match(s)
        if m:
            amt = self._opt_int_from_groups(m.group(2), m.group(4), m.group(5), m.group(8), m.group(11))
            src = (
                m.group(1)
                or m.group(3)
                or m.group(7)
                or m.group(6)
                or m.group(9)
                or m.group(10)
                or "poison"
            ).strip()
            return ParsedEvent(
                kind="combat_dot",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "dot_damage",
                    "source": src,
                    "actor": src,
                    "target": "player",
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = COMBAT_HEAL_RE.match(s)
        if m:
            amt = self._opt_int_from_groups(m.group(1), m.group(4), m.group(5))
            healer = m.group(2).strip() if m.group(2) else "player"
            spell_hint = m.group(3) or m.group(6)
            return ParsedEvent(
                kind="combat_heal",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "healing",
                    "actor": healer,
                    "target": "player",
                    "spell": spell_hint.strip() if spell_hint else None,
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = COMBAT_REGEN_RE.match(s)
        if m:
            amt = self._opt_int_from_groups(m.group(1), m.group(2), m.group(3))
            return ParsedEvent(
                kind="combat_regen",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "regeneration",
                    "actor": "player",
                    "target": "player",
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = COMBAT_RESIST_RE.match(s)
        if m:
            if m.group(1) and m.group(2):
                r_type, r_target, r_actor, r_eff = m.group(2).lower(), m.group(1).strip(), "player", m.group(3).strip()
            elif m.group(4) and m.group(5):
                r_type, r_target, r_actor, r_eff = "unaffected", m.group(4).strip(), "player", m.group(6).strip()
            elif m.group(7) and m.group(8):
                r_type, r_target, r_actor, r_eff = "unaffected", m.group(7).strip(), "player", None
            elif m.group(9) and m.group(10):
                r_type, r_target, r_actor, r_eff = "resist", m.group(9).strip(), "player", m.group(11).strip()
            elif m.group(12) and m.group(13):
                r_type, r_target, r_actor, r_eff = "unaffected", m.group(14).strip(), "player", m.group(12).strip()
            else:
                r_type = "resist"
                r_target = "player"
                r_actor = m.group(16).strip() if m.group(16) else None
                r_eff = m.group(17).strip() if m.group(17) else None
            return ParsedEvent(
                kind="combat_resist",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "save_or_resist",
                    "resist_type": r_type,
                    "actor": r_actor,
                    "target": r_target,
                    "effect": r_eff,
                },
            )

        m = COMBAT_SKILL_FAIL_RE.match(s)
        if m:
            skill_hint = (m.group(1) or m.group(2) or m.group(3) or m.group(5) or m.group(6) or "").strip() or None
            target_hint = m.group(7).strip() if m.group(7) else None
            return ParsedEvent(
                kind="combat_skill_fail",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "spell_or_skill_failure",
                    "actor": "player",
                    "target": target_hint,
                    "attack": skill_hint,
                    "reason": s,
                },
            )

        m_rem = AFFECT_REMOVED_RE.match(s)
        if m_rem:
            aff_nm = (m_rem.group(1) or m_rem.group(2) or m_rem.group(3) or m_rem.group(4) or m_rem.group(5) or "").strip().lower()
            if not aff_nm and "vision" in s.lower() or "see again" in s.lower():
                aff_nm = "blind"
            elif not aff_nm and "warm feeling" in s.lower():
                aff_nm = "poison"
            return ParsedEvent(
                kind="spell_affect",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "affect_removed",
                    "affect_phase": "removed",
                    "affect_name": aff_nm or "affect",
                    "target": "player",
                },
            )

        m_app = AFFECT_APPLIED_RE.match(s)
        if m_app:
            aff_nm = (m_app.group(1) or m_app.group(2) or m_app.group(3) or m_app.group(4) or m_app.group(5) or m_app.group(6) or m_app.group(7) or "").strip().lower()
            if not aff_nm:
                low_s = s.lower()
                if "dark" in low_s or "see a thing" in low_s:
                    aff_nm = "blind"
                elif "stone" in low_s:
                    aff_nm = "stoneskin"
                elif "bark" in low_s:
                    aff_nm = "barkskin"
                elif "protect" in low_s:
                    aff_nm = "protection"
                elif "eyes tingle" in low_s:
                    aff_nm = "detect"
                else:
                    aff_nm = "buff"
            polarity = "debuff" if aff_nm in ("poison", "poisoned", "blind", "blinded", "curse", "cursed", "unclean") else "buff"
            return ParsedEvent(
                kind="spell_affect",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "affect_applied",
                    "affect_phase": "applied",
                    "affect_name": aff_nm,
                    "affect_polarity": polarity,
                    "target": "player",
                },
            )

        if SPELL_AFFECT_RE.match(s):
            return ParsedEvent(
                kind="spell_affect",
                plain=s,
                raw_ansi=raw_ansi,
                data={},
            )

        if HELP_TEXT_RE.match(s):
            return ParsedEvent(
                kind="help_text",
                plain=s,
                raw_ansi=raw_ansi,
                data={},
            )

        if AMBIENT_ROOM_RE.match(s):
            return ParsedEvent(
                kind="room_ambient",
                plain=s,
                raw_ansi=raw_ansi,
                data={},
            )

        if COMMAND_FAILURE_LINE_RE.match(s):
            return ParsedEvent(
                kind="command_failure",
                plain=s,
                raw_ansi=raw_ansi,
                data={"reason": s},
            )

        m = MOB_BENIGN_PRESENCE_RE.match(s)
        if m:
            return ParsedEvent(
                kind="mob_presence",
                plain=s,
                raw_ansi=raw_ansi,
                data={"mob": m.group(1).strip()},
            )

        m = OUTGOING_SMITE_RE.match(s)
        if m:
            amt = self._opt_int_from_groups(m.group(4), m.group(5))
            return ParsedEvent(
                kind="combat_outgoing",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "player_damage_dealt",
                    "actor": "player",
                    "attack": m.group(1).strip(),
                    "verb": m.group(2).strip(),
                    "target": m.group(3).strip(),
                    "severity_tier": 19,
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = OUTGOING_MULTI_WORD_HIT_RE.match(s)
        if m:
            verb = m.group(2).strip()
            amt = self._opt_int_from_groups(m.group(4), m.group(5))
            return ParsedEvent(
                kind="combat_outgoing",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "player_damage_dealt",
                    "actor": "player",
                    "attack": m.group(1).strip(),
                    "verb": verb,
                    "target": m.group(3).strip(),
                    "severity_tier": self._verb_severity_tier(verb) or 1,
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = OUTGOING_HIT_RE.match(s)
        if m and m.group(2).strip().lower() not in _NON_COMBAT_COPULAS:
            verb = m.group(2).strip()
            amt = self._opt_int_from_groups(m.group(4), m.group(5))
            return ParsedEvent(
                kind="combat_outgoing",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "player_damage_dealt",
                    "actor": "player",
                    "attack": m.group(1).strip(),
                    "verb": verb,
                    "target": m.group(3).strip(),
                    "severity_tier": self._verb_severity_tier(verb),
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = OUTGOING_DIRECT_HIT_RE.match(s)
        if m:
            verb = (m.group(1) or m.group(5) or "").strip()
            target_txt = (m.group(2) or m.group(6) or "").strip()
            amt = self._opt_int_from_groups(m.group(3), m.group(4), m.group(7))
            return ParsedEvent(
                kind="combat_outgoing",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "player_damage_dealt",
                    "actor": "player",
                    "attack": verb.lower(),
                    "verb": verb,
                    "target": target_txt,
                    "severity_tier": self._verb_severity_tier(verb),
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = INCOMING_SMITE_RE.match(s)
        if m:
            amt = self._opt_int_from_groups(m.group(4), m.group(5))
            return ParsedEvent(
                kind="combat_incoming",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "player_damage_received",
                    "attacker": m.group(1).strip(),
                    "actor": m.group(1).strip(),
                    "target": "player",
                    "attack": m.group(2).strip(),
                    "verb": m.group(3).strip(),
                    "severity_tier": 19,
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = INCOMING_MULTI_WORD_HIT_RE.match(s)
        if m:
            verb = m.group(3).strip()
            amt = self._opt_int_from_groups(m.group(4), m.group(5))
            return ParsedEvent(
                kind="combat_incoming",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "player_damage_received",
                    "attacker": m.group(1).strip(),
                    "actor": m.group(1).strip(),
                    "target": "player",
                    "attack": m.group(2).strip(),
                    "verb": verb,
                    "severity_tier": self._verb_severity_tier(verb) or 1,
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = INCOMING_HIT_RE.match(s)
        if m and m.group(3).strip().lower() not in _NON_COMBAT_COPULAS:
            verb = m.group(3).strip()
            amt = self._opt_int_from_groups(m.group(4), m.group(5))
            return ParsedEvent(
                kind="combat_incoming",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "player_damage_received",
                    "attacker": m.group(1).strip(),
                    "actor": m.group(1).strip(),
                    "target": "player",
                    "attack": m.group(2).strip(),
                    "verb": verb,
                    "severity_tier": self._verb_severity_tier(verb),
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        m = INCOMING_DIRECT_HIT_RE.match(s)
        if m:
            verb = m.group(2).strip().lower()
            amt = self._opt_int_from_groups(m.group(3), m.group(4))
            return ParsedEvent(
                kind="combat_incoming",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "player_damage_received",
                    "attacker": m.group(1).strip(),
                    "actor": m.group(1).strip(),
                    "target": "player",
                    "attack": "attack",
                    "verb": verb,
                    "severity_tier": self._verb_severity_tier(verb),
                    "amount": amt,
                    "amount_known": amt is not None,
                },
            )

        return None


_KIND_TO_COMBAT_CATEGORY = {
    "combat_outgoing": "player_damage_dealt",
    "combat_incoming": "player_damage_received",
    "combat_heal": "healing",
    "combat_regen": "regeneration",
    "combat_dot": "dot_damage",
    "combat_miss": "miss",
    "combat_resist": "save_or_resist",
    "combat_skill_fail": "spell_or_skill_failure",
    "combat_kill": "combat_termination",
    "combat_xp": "combat_termination",
    "combat_flee": "combat_termination",
    "combat_flee_xp": "combat_termination",
    "combat_death": "combat_termination",
}


def classify_combat_event(
    event_or_line: ParsedEvent | str,
    *,
    in_combat: bool = False,
) -> dict[str, Any]:
    """Return canonical Phase 2C combat observation classification for a ParsedEvent or line.

    Never fabricates numeric damage amounts when the MUD text provides none.
    """
    if isinstance(event_or_line, ParsedEvent):
        evt = event_or_line
    else:
        sp = StreamParser()
        parsed = sp.feed_line(str(event_or_line))
        evt = (
            parsed[0]
            if parsed
            else ParsedEvent(
                kind="unknown",
                plain=strip_ansi(str(event_or_line)).strip(),
                raw_ansi=str(event_or_line),
            )
        )

    d = evt.data or {}
    category = str(d.get("category") or "")
    if not category:
        if evt.kind == "combat_avoidance":
            act = str(d.get("action") or "").strip().lower()
            category = act if act in ("dodge", "parry", "block") else "dodge"
        elif evt.kind == "spell_affect":
            phase = str(d.get("affect_phase") or "").strip().lower()
            if phase in ("applied", "removed"):
                category = f"affect_{phase}"
            else:
                category = "unknown"
        elif evt.kind == "command_failure" and in_combat:
            category = "spell_or_skill_failure"
        else:
            category = _KIND_TO_COMBAT_CATEGORY.get(evt.kind, "unknown")

    if category not in COMBAT_EVENT_CATEGORIES:
        category = "unknown"

    raw_amt = d.get("amount")
    amt: Optional[int] = int(raw_amt) if (raw_amt is not None and not isinstance(raw_amt, bool)) else None
    amount_known = bool(d.get("amount_known")) and (amt is not None)
    if not amount_known:
        amt = None

    actor = d.get("actor") or d.get("attacker")
    if not actor and category == "player_damage_dealt":
        actor = "player"
    target = d.get("target") or d.get("corpse_of") or d.get("defender")
    if not target and category in ("player_damage_received", "healing", "regeneration", "dot_damage"):
        target = "player"

    return {
        "category": category,
        "event_kind": evt.kind,
        "actor": str(actor).strip() if actor else None,
        "target": str(target).strip() if target else None,
        "attack": str(d.get("attack") or "").strip() or None,
        "verb": str(d.get("verb") or d.get("action") or "").strip() or None,
        "severity_tier": int(d["severity_tier"]) if d.get("severity_tier") is not None else None,
        "amount": amt,
        "amount_known": amount_known,
        "affect_name": str(d.get("affect_name") or "").strip() or None,
        "affect_polarity": str(d.get("affect_polarity") or "").strip() or None,
        "plain": evt.plain,
        "raw_ansi": evt.raw_ansi,
        "is_combat_signal": category != "unknown" or evt.kind in ("combat_condition", "combat_arrival"),
        "data": dict(d),
    }
