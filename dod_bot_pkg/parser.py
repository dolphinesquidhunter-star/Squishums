"""Strict fact-based parser for Dawn of Demise (SMAUG-based MUD)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")

NORMAL_PROMPT_RE = re.compile(
    r"^\[(-?\d+)/(\d+)hp\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)mv\s+Room:\s*(?:<#(-?\d+)>|(-?\d+))\s*\]\s*>\s*$",
    re.IGNORECASE,
)
STARTER_PROMPT_RE = re.compile(
    r"^<(-?\d+)(?:/(\d+))?hp\s+(\d+)(?:/(\d+))?([A-Za-z]+)\s+(\d+)(?:/(\d+))?mv\s+[\(\[]([^)\]]+)[\)\]]\s*>\s*$",
    re.IGNORECASE,
)
TYPE_HELP_START_PROMPT_RE = re.compile(
    r"^<\s*Type\s+HELP\s+START\s*>\s*(?:>\s*)?$",
    re.IGNORECASE,
)
COMBAT_PROMPT_RE = re.compile(
    r"^<(-?\d+)/(\d+)hp\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)mv\s+(\d+)/(\d+)\s+([^\s>]+)\s*>\[([^\]]+)\]\s*$",
    re.IGNORECASE,
)
STD_NUMERIC_PROMPT_RE = re.compile(
    r"^<(-?\d+)/(\d+)\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)(?:/(\d+))?mv\s+(-?\d+)/(-?\d+)(?:\s+(-?\d+|[A-Za-z-]+))?\s*>\s*(?:\[([^\]]+)\])?\s*$",
    re.IGNORECASE,
)
BOT_PROMPT_RE = re.compile(
    r"^\[BOT\|(-?\d+)/(\d+)hp\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)mv\s+([^\s\]]+)\s+(\d+)/(\d+)\s+([^\s\]]+)(?:\s+(.*?))?\s*\]\s*>\s*$",
    re.IGNORECASE,
)
BOT_FPROMPT_RE = re.compile(
    r"^<BOTF\|(-?\d+)/(\d+)hp\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)([A-Za-z]+)\s+(\d+)/(\d+)mv\s+([^\s>]+)\s+(\d+)/(\d+)\s+([^\s>]+)(?:\s+(.*?))?\s*>\s*$",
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
KEYWORD_TOKEN_RE = re.compile(
    r"'([^']+)'|\"([^\"]+)\"|(?<!\S)['\"]([^'\"\n]+)$|(\S+)"
)
SLIST_ENTRY_RE = re.compile(
    r"(Spell|Skill|Weapon|Tongue|Trap)\s+(\d+):\s+(.+?)\s*\((\d+)%\)"
)
SLIST_DETAIL_ENTRY_RE = re.compile(
    r"(Spell|Skill|Weapon|Tongue|Trap)\s*:\s*([A-Za-z0-9' -]+?)"
    r"(?:\s+Current:\s*(\d+)%?)?"
    r"\s+Max:\s*(\d+)%?"
    r"(?:\s+MinPos:\s*([A-Za-z]+)(?:\s*\(([^)]+)\))?)?",
    re.IGNORECASE,
)
SLIST_LEVEL_HDR_RE = re.compile(r"^\s*Level\s+(\d+)\s*:?\s*$", re.IGNORECASE)
SLIST_DECOR_RE = re.compile(r"^\s*(?:SPELL\s*(?:&\s*)?SKILL\s*LIST|[-=_]{3,})\s*$", re.IGNORECASE)
SLIST_ANY_RE = re.compile(
    r"(?:(?:Spell|Skill|Weapon|Tongue|Trap)\s+\d+:)"
    r"|(?:(?:Level\s+\d+\s*:\s*)?(?:Spell|Skill|Weapon|Tongue|Trap)\s*:\s*.+?\s+(?:Current:\s*\d|Max:\s*\d))",
    re.IGNORECASE,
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
    r"^(?:You are (?:\w+\s+)?hungry|You are STARVING(?:\s+to\s+death)?|You are starving(?:\s+to\s+death)?|You are famished|You (?:are|feel) a mite peckish)[.!]*$",
    re.IGNORECASE,
)

THIRST_RE = re.compile(
    r"^(?:You are (?:\w+\s+)?thirsty|You are DYING of THIRST|You are dying of thirst|Your mouth is parched|You feel parched)[.!]*$",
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
    "jar": 8, "jars": 8,
    "thrash": 9, "thrashes": 9,
    "rend": 9, "rends": 9,
    "lacerate": 10, "lacerates": 10,
    "decimate": 10, "decimates": 10,
    "devastate": 11, "devastates": 11,
    "cleave": 11, "cleaves": 11,
    "maim": 12, "maims": 12,
    "traumatize": 12, "traumatizes": 12,
    "mutilate": 13, "mutilates": 13,
    "mangle": 13, "mangles": 13,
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
    rf"^Your (.+?) (_?[A-Za-z]+_?) (.+?){_DMG_AMOUNT_TAIL}[!.]?$"
)
INCOMING_SMITE_RE = re.compile(
    rf"^(.+?)(?:'s|s') (.+?) (\*{{2,4}}\s+[A-Z]+\s+\*{{2,4}}) you{_DMG_AMOUNT_TAIL}[.!]$"
)
INCOMING_MULTI_WORD_HIT_RE = re.compile(
    rf"^(.+?)(?:'s|s') (.+?) (barely scratch(?:es)?|does UNSPEAKABLE things to) you{_DMG_AMOUNT_TAIL}[.!]$",
    re.IGNORECASE,
)
INCOMING_HIT_RE = re.compile(
    rf"^(.+?)(?:'s|s') (.+?) (_?[a-zA-Z]+_?) you{_DMG_AMOUNT_TAIL}[.!]$"
)
INCOMING_DIRECT_HIT_RE = re.compile(
    rf"^(.+?)\s+_?(barely scratches?|hits|slashes|bites|strikes|mauls|claws|attacks|"
    rf"stings|gnaws|scratches|grazes|brushes|bruises|injures|wounds|thrashes|jars|"
    rf"rends|lacerates|cleaves|traumatizes|mangles|shreds|butchers|pulverizes|"
    rf"decimates|devastates|maims|mutilates|disembowels|eviscerates|massacres|"
    rf"obliterates|annihilates|crushes|bashes|rips|tears|pummels|smites|chars|"
    rf"burns|blasts|stabs|backstabs|kicks|breathes(?: on)?)_?\s+you{_DMG_AMOUNT_TAIL}[.!]?$",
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
    r"You\s+(resist|save against)\s+(.+?)(?:'s\s+([^.!]+?))?|"
    r"(.+?)\s+makes?\s+(?:a|its|their|his|her)\s+(saving\s+throw)(?:\s+against\s+(?:your\s+)?([^.!]+?))?"
    r")[.!]?$",
    re.IGNORECASE,
)
COMBAT_SKILL_FAIL_RE = re.compile(
    r"^(?:"
    r"You lost your concentration[.!]?|"
    r"Something distracts you,?\s+and you lose your concentration[.!]?|"
    r"This round of battle is too hectic to concentrate properly[.!]?|"
    r"There wasn't enough time this round to complete the casting[.!]?|"
    r"You get a mental block mid-way through the casting[.!]?|"
    r"Cast the spell on whom\?|"
    r"This fighting style is too demanding for that!?|"
    r"You nearly trip in a lame attempt to adopt (?:an?|the)\s+(.+?)\s+fighting style[.!]?|"
    r"You are (?:too stunned|hurt far too bad) for that[.!]?|"
    r"You are too stunned to do that[.!]?|"
    r"You fail(?:ed)?(?:\s+to\s+(?:cast|perform|use|land|execute)\s+(.+?)|\s+your\s+(.+?))?[.!]?|"
    r"Your\s+(?:spell|skill|attack|cast|(.+?))\s+(?:fumbles?|backfires?|fizzles?)(?:\s+(.*))?[.!]?|"
    r"(?:The\s+spell|Your\s+casting)\s+fizzles?(?:\s+away)?[.!]?|"
    r"You\s+fizzle(?:\s+(?:the|your)\s+(.+?))?[.!]?|"
    r"You fumble(?:\s+(?:your\s+)?(.+?))?[.!]?|"
    r"You\s+(?:don't|do not)\s+have\s+enough\s+(?:mana|blood|bp|psi|movement)[.!]?|"
    r"Not enough\s+(?:mana|blood|bp|psi)(?:\s+to\s+cast.*)?[.!]?|"
    r"Your\s+(.+?)\s+fails\s+against\s+(.+?)[.!]?|"
    r"You(?:'re|\s+feel)\s+too\s+relaxed\s+to\s+cast\s+that\s+spell[.!]?|"
    r"You\s+must\s+be\s+standing(?:\s+to\s+do\s+that)?[.!]?|"
    r"You(?:'d)?\s+better\s+stand\s+up(?:\s+first)?[.!]?|"
    r"You\s+can(?:'t|not)\s+do\s+that\s+while\s+(?:resting|sitting|sleeping)[.!]?"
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
    r"(Your bleeding wounds|Poison|The poison|Acid|Fire|Flames|Plague)\s+(?:hurt|burn|burns|ravage|ravages|sicken|sickens|damage|damages)\s+(?:you|in your veins|through your veins|your veins|your flesh|your body)(?:\s+for\s+(\d+)\s+(?:points?\s+of\s+)?damage)?[.!]?|"
    r"You wish that your wounds would stop (?:bleeding)\s+so\s+much!?|"
    r"You've been hit!|"
    r"You are already (?:resting|standing|sitting|sleeping)\.?"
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
PLAYER_DEATH_RE = re.compile(
    r"^(?:You have been KILLED!!|\.\.\.Everything begins to fade to black\.)$",
    re.IGNORECASE,
)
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
    r"^You get (\d+) (copper|silver|electrum|gold|platinum|mithril) pieces? from the corpse of (.+?)\.$",
    re.IGNORECASE,
)
CORPSE_LOOT_ITEM_RE = re.compile(
    r"^You get (.+?) from the corpse of (.+?)\.$"
)
CORPSE_DROP_GROUND_RE = re.compile(
    r"^(.+?)\s+falls to the ground from the corpse of\s+(.+?)\.?$",
    re.IGNORECASE,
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
    rf"(?:floats|walks|flies|rushes|charges|slithers|crawls|breaks)\s+(?:through\s+the\s+floor|(?:(up|down|in)|(?:(?:up|down|in)\s+)?from\s+(?:the\s+)?({_MOB_DIRS_PAT})))|"
    rf"has\s+arrived)[.!]$",
    re.IGNORECASE,
)
MOB_DEPARTURE_RE = re.compile(
    r"^(.+?)\s+(?:leaves|floats|walks|flies|rushes|slithers|crawls|heads)\s+(?:to\s+(?:the\s+)?)?"
    r"(north|south|east|west|northeast|northwest|southeast|southwest|up|down|away)\.?$",
    re.IGNORECASE,
)
FOE_FLED_RE = re.compile(
    r"^(.+?)\s+flees(?:\s+head\s+over\s+heels)?[!.]?$",
    re.IGNORECASE,
)
MOB_FLOAT_ARRIVAL_RE = MOB_ARRIVAL_RE
MOB_GREETING_RE = re.compile(
    r"^(.+?)\s+(?:looks up from (?:his|her|its|their) work momentarily as .+? enters|greets you(?: warmly| coldly| with a nod)?|welcomes you.*)\.?$",
    re.IGNORECASE,
)
MOB_TELL_RE = re.compile(
    r"^(.+?)\s+(?:tells you|whispers to you|asks you|says(?: to you)?)[.,:]\s+[\"'](.+)[\"']$",
    re.IGNORECASE,
)
AMBIENT_ROOM_RE = re.compile(
    r"^(?:"
    r"The sound of a hammer against metal,?\s+comes from the [a-z]+\.|"
    r"The clash of steel can be heard in the distance\.|"
    r"The chest of armor in the corner beckons you near it\.|"
    r"(?:(?:The|A)\s+)?magical fire crackles\.?|"
    r"You hear seagulls in the distance.*|"
    r"The magical energies of this room are absorbed!|"
    r"A strong magical force pulls you into one direction\.|"
    r"However,\s+before your deity comes to collect your soul,.*|"
    r"You feel yourself leaving your body\.\.\..*|"
    r"The snow flurries are gradually replaced by .+?\."
    r"|(?:It starts|It stops) (?:to )?(?:rain|raining|snow|snowing)\.?|"
    r"The (?:sun rises in the east|sun (?:sets|slowly disappears) in the west|clouds disappear|lightning has stopped|day has begun|night has begun)\.?|"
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
    r"(?:You utter|.+?\s+utters?) the words?,?\s*['\"].+?['\"]\.?|"
    r"You feel (?:righteous|less protected|calmer|more armored|a warm glow.*|your .+ (?:increase|decrease|fade)|someone protecting you.*|better|invigorated|healed)\.?|"
    r"You are surrounded by (?:a |an ).+ aura\.|"
    r"A warm feeling fills your body\.|"
    r"A (?:white|blue|red|golden|translucent|shimmering) (?:aura|shield|glow|mist) .+|"
    r"(?:Your|The)\s+.+?\s+(?:wears\s+off|fades\s+away)\.?|"
    r"(?:The )?(?:magic|spell|aura|glow) (?:around you |on you )?fades(?: away)?\.|"
    r"Spell:\s*['\"].+?['\"].*|"
    r"You are affected by:\s*$|"
    r"No affects\.|"
    r"No cantrip or skill affects you\.?|"
    r"Affected:\s+.+|"
    r"You glow with a .+ light\.|"
    r"Your skin turns (?:to stone|hard as bark)\.|"
    r"Your eyes tingle\.|"
    r"You launch yourself into a series of rigorous warm-up exercises\.|"
    r"You launch yourself into a series of warm-up exercises but you develop cramps in your side\.|"
    r"Your muscles have cooled down\.?|"
    r"You adopt (?:a|an)\s+.+?\s+fighting style\.?"
    r")$",
    re.IGNORECASE,
)
HELP_TEXT_RE = re.compile(
    r"^(?:"
    r"Syntax:\s*.+|"
    r"See also:\s*.+|"
    r"Help for '[^']+':.*|"
    r"[-=+*~]{5,}|"
    r"\+[-=]{4,}\+|"
    r"No help on ['\"].+?['\"]\.?|"
    r"No help on that (?:word|topic)\.?|"
    r"Related(?:\s+topics)?:\s*.+"
    r")$",
    re.IGNORECASE,
)
RECALL_MENU_LINE_RE = re.compile(
    r"^(?:"
    r"Possible recall locations:\s*$|"
    r"\d+\s+--\s+.+$|"
    r"Recall point set to:\s+.+$"
    r")",
    re.IGNORECASE,
)
SKILL_PRACTICE_RE = re.compile(
    r"^You practice ([^.!]+?)(?:[.!]?\s*\((\d+)%\))?[.!]?$",
    re.IGNORECASE,
)
STATUS_OUTPUT_LINE_RE = re.compile(
    r"^(?:"
    r"Your body is moving at .+ rate\.?$|"
    r"You feel great\.?$|"
    r"You are (?:standing|sitting|resting|sleeping|fighting)\.?$|"
    r"You have \d+ practice sessions? left\.?$|"
    r"Weight:\s*\d+\s*\(max\s*\d+\).*$|"
    r"a chest of armor is empty\.?$|"
    r"You put .+ in .+\.?$|"
    r"You drop .+\.?$|"
    r"Quest\s+Name\s*\|\s*Area(?:\s*\|\s*Complete(?:d)?)?$|"
    r"[-+]+\+[-+]+\+[-+]+$|"
    r"Ok\.?$"
    r")",
    re.IGNORECASE,
)
COMMAND_FAILURE_LINE_RE = re.compile(
    r"^(?:"
    r"You do not see that here\.|"
    r"You see nothing like that here\.|"
    r"You don't see .+|"
    r"They(?:'re|\s+are|\s+aren't|\s+are not)\s+not?\s*here\.|"
    r"They(?:'re\s+not|\s+aren't|\s+are\s+not)\s+here\.|"
    r"You do not have that item\.|"
    r"You (?:are not|aren't) using that item\.|"
    r"You (?:cannot|can't) (?:wear|wield|hold|use) .+|"
    r"You can't fight in this sanctuary\.|"
    r"No way!\s*You are still fighting!|"
    r"You are too stunned to do that!|"
    r"You must be level \d+ to use this object\.|"
    r".+?\s+won't fit overtop\b.*|"
    r".+?\s*:\s*you can't carry that many items\.|"
    r"I'm sorry .+,\s+but you don't have enough (?:copper|silver|gold|coins)\.|"
    r"Alas, you cannot go that way\.|"
    r"You cannot go that way\.|"
    r"The door is closed\.|"
    r"It's already open\.|"
    r"The wall is made of .+ and seems to be quite Impenetrable\.|"
    r"Nah\.\.\.\s+You feel too relaxed\.\.\.|"
    r"Nothing happens\.|"
    r"Config which option\?|"
    r"Huh\?"
    r")$",
    re.IGNORECASE,
)
MOB_BENIGN_PRESENCE_RE = re.compile(
    r"^(.+?) (?:stands here,?\s+ready to attack|is sneaking around here|is hovering here|stands proudly before you|is here(?: forging weapons and armor)?)\.$",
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
    r"is covered in blood|"
    r"is leaking guts|"
    r"is almost dead|"
    r"has massive internal bleeding|"
    r"is DYING|"
    r"is incapacitated|"
    r"is mortally wounded|"
    r"is stunned"
    r")\.?$",
    re.IGNORECASE,
)
FLEE_SUCCESS_RE = re.compile(
    r"^You flee(?: head over heels)?(?: from combat)?!(?:\s+You lose (\d+) experience points\.)?$",
    re.IGNORECASE,
)
FLEE_LOST_XP_RE = re.compile(r"^You lost (\d+) exps?!$", re.IGNORECASE)

SPECIAL_TRIGGER_PROMPT_RE = re.compile(
    r"\bType\s+['\"]?([a-z][a-z0-9_ -]{1,35})['\"]?\s+(?:in\s+order\s+)?to\s+([^.\n!]+)",
    re.IGNORECASE,
)
TRANSPORT_WAIT_RE = re.compile(
    r"(?:^|\b)(?:"
    r"In just a second|"
    r"Please wait|"
    r"As soon as everyone is aboard|"
    r"The (?:ship|ferry|boat|airship|barge|vessel) (?:prepares to|sets sail|begins to|departs|casts off)"
    r")\b",
    re.IGNORECASE,
)
TRANSPORT_DOCK_RE = re.compile(
    r"(?:^|\b)(?:"
    r"We have docked|"
    r"The (?:ship|ferry|boat|airship|barge|vessel) (?:docks|has arrived|arrives at|lands|pulls into port)|"
    r"You step ashore"
    r")\b",
    re.IGNORECASE,
)
_FARE_RE = re.compile(
    r"(\d[\d,]*)\s*(platinum|plat|pp|gold|gp|electrum|ep|silver|sp|copper|cp)\b",
    re.IGNORECASE,
)

FOE_NEARLY_DEAD_RE = re.compile(
    r"\b(?:awful|dying|nearly\s+dead|almost\s+dead|covered\s+in\s+blood|leaking\s+guts|bleeding\s+heavily|bleeding\s+profusely|massive\s+internal\s+bleeding)\b",
    re.IGNORECASE,
)
STUN_HOLD_SEC: float = 12.0
FUMBLE_RE = re.compile(
    r"pick your nose instead|under a pile of other stuff|beyond your grasp|In just a second",
    re.IGNORECASE,
)
LIGHT_OUT_RE = re.compile(
    r"\b(?:lantern|lamp|torch|candle)s?\s+goes\s+out\b|your light burns out|flickers and dies",
    re.IGNORECASE,
)
HALLUC_RE = re.compile(
    r"coming to get you\.\.\.\s*coming to take you away|"
    r"The ground\.\.\.\s*seems to be squirming|"
    r"something is terribly wrong|"
    r"damn little fairies keep laughing|"
    r"You are everywhere and everything|"
    r"you can'?t sit still|"
    r"calm yourself down enough to sleep|"
    r"screaming out at you|"
    r"You feel the end is near|"
    r"purple dragons|pink elephants|crawling with spiders|walls are breathing|"
    r"^\s*(?:\([^)]+\)\s*)?(?:your left hand|the solution to cold fusion|your gravestone|an event horizen|the thermodynamic quantity entropy)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
IN_BANK_RE = re.compile(r"In the bank\s*:(.*)", re.IGNORECASE | re.DOTALL)
DOD_SHOP_LINE_RE = re.compile(r"^\s*(\d+)\s+(.+?)\s*\.{3,}\s*\[([^\]]+)\]\s*$")
TYPE_SKIP_CMDS: frozenset[str] = frozenset(
    {
        "help", "practice", "prac", "train", "config", "quit", "delete",
        "password", "save", "who", "score", "say", "tell", "yell", "shout", "chat",
    }
)
MENTAL_LINES: tuple[tuple[str, int], ...] = (
    ("You are completely messed up", -100),
    ("You are barely conscious", -100),
    ("You can barely keep your eyes open", -90),
    ("You are extremely drowsy", -80),
    ("You feel very unmotivated", -70),
    ("You feel sedated", -60),
    ("You feel sleepy", -50),
    ("You feel tired", -40),
    ("You could use a rest", -30),
    ("You feel a little under the weather", -20),
    ("You feel fine", -10),
    ("You feel great", 0),
    ("You feel energetic", 10),
    ("Your mind is racing", 20),
    ("You can't think straight", 30),
    ("Your mind is going 100 miles an hour", 40),
    ("You are high as a kite", 50),
    ("Your mind and body are slipping apart", 60),
    ("Reality is slipping away", 70),
    ("You have no idea what is real, and what is not", 80),
    ("You feel immortal", 90),
    ("You are a Supreme Entity", 100),
)
FAVOR_RANKS: tuple[str, ...] = (
    "damned",
    "hated",
    "despised",
    "abandoned",
    "disowned",
    "dishonored",
    "disliked",
    "shunned",
    "ignored",
    "tolerated",
    "liked",
    "respected",
    "favored",
    "praised",
    "honored",
    "cherished",
    "loved",
)


def parse_mental_state_line(text: str) -> Optional[int]:
    """Parse SMAUG/DoD mental-state prose from score output into [-100..100]."""
    clean = strip_ansi(str(text or "")).strip().lower()
    if not clean:
        return None

    # Explicit numeric variants are authoritative when a server exposes them.
    numeric = re.search(r"\bmental\s+state\s*(?:is|:|=)\s*(-?\d+)\b", clean)
    if numeric:
        return max(-100, min(100, int(numeric.group(1))))

    # Verified DoD/SMAUG endpoint phrases. Keep unknown prose unclassified rather
    # than inventing a percentage from unrelated score text.
    if re.search(r"\b(?:supreme\s+entity|completely\s+sane|perfect\s+mental\s+state)\b", clean):
        return 100
    if re.search(r"\bcompletely\s+messed\s+up\b", clean):
        return -100
    if re.search(r"\bnormal\s+mental\s+state\b", clean):
        return 0
    return None

_QUEST_ANN_CHAT_GUARD_RE = re.compile(
    r"^(?:You\s+(?:chat|say|tell|gossip|yell|shout|whisper|auction)\b|"
    r"[^:\n]{1,40}\s+(?:chats|says|gossips|auctions|yells|shouts|whispers|asks|answers)\b|"
    r"[A-Za-z][A-Za-z0-9_-]{1,20}\s+tells?\s+you\b|"
    r"\[?(?:Chat|Gossip|Auction|OOC|Music|Say|Tell)\]?\s*:)",
    re.IGNORECASE,
)
_QUEST_ANN_TAG_RE = re.compile(
    r"^\s*(?:\[(?P<tag>Quest|Quests|Announce(?:ment)?|Global|System|Info)\]|<\s*(?P<tag2>Quest)\s*>)\s*(?P<body>.+?)\s*$",
    re.IGNORECASE,
)
_QUEST_ANN_COMPLETED_RE = re.compile(
    r"^(?P<player>[A-Za-z][A-Za-z0-9_-]{1,20})\s+"
    r"(?:has\s+(?:just\s+)?completed|just\s+completed|completed|just\s+finished|has\s+finished|finished|solved)\s+"
    r"(?:(?:the|a|an|their|his|her)\s+)?quest(?P<rest>.*)$",
    re.IGNORECASE,
)
_QUEST_ANN_CONGRATS_RE = re.compile(
    r"^(?:Congratulate|Congratulations\s+to)\s+(?P<player>[A-Za-z][A-Za-z0-9_-]{1,20})\s+"
    r"(?:on|for)\s+(?:completing|finishing|solving)\s+(?:(?:the|a|an|their|his|her)\s+)?quest(?P<rest>.*)$",
    re.IGNORECASE,
)
_QUEST_ANN_NON_PLAYER_SUBJECTS = frozenset({
    "you",
    "your",
    "the",
    "this",
    "that",
    "a",
    "an",
    "someone",
    "player",
    "quest",
    "questmaster",
    "system",
})
_QUEST_ANN_REWARD_SPLIT_RE = re.compile(
    r"(?:^|\s)(?:and\s+(?:earned|received|gained)|for(?=\s+(?:\d+|a\s+reward|reward|glory|exp|xp|qp|gold|coins?))|"
    r"earning|receiving|gaining|reward(?:ed)?\s*:)\s*(?P<rewards>.+)$",
    re.IGNORECASE,
)


def parse_quest_announcement_line(line: str) -> Optional[dict[str, Any]]:
    """Conservatively parse public DoD quest-completion announcements without matching chat/tell chatter.

    NOTE: Exact verbatim DoD server broadcast wording is unverified in local repo transcripts;
    patterns target conservative tagged & untagged global system broadcast families.
    """
    clean = strip_ansi(str(line or "")).strip()
    if not clean or len(clean) < 12 or _QUEST_ANN_CHAT_GUARD_RE.match(clean):
        return None

    tagged_channel: Optional[str] = None
    body = clean
    m_tag = _QUEST_ANN_TAG_RE.match(clean)
    if m_tag:
        tagged_channel = (m_tag.group("tag") or m_tag.group("tag2") or "").strip()
        body = m_tag.group("body").strip()
        if not body or _QUEST_ANN_CHAT_GUARD_RE.match(body):
            return None

    # Untagged broadcasts must never be confused with direct player private messages/RP quotes
    if not tagged_channel and (":" in body and not re.search(r"\bquest\s*:", body, re.IGNORECASE)):
        return None

    m_body = _QUEST_ANN_COMPLETED_RE.match(body)
    format_family = "completed_quest"
    if not m_body:
        m_body = _QUEST_ANN_CONGRATS_RE.match(body)
        format_family = "congratulate_quest"
    if not m_body:
        return None

    player_name = m_body.group("player").strip()
    if not player_name or player_name.lower() in _QUEST_ANN_NON_PLAYER_SUBJECTS:
        return None

    rest = (m_body.group("rest") or "").strip()
    rest_clean = rest.strip(" \t\r\n.!")
    if rest_clean.startswith(":"):
        rest_clean = rest_clean[1:].strip()
    elif rest_clean.startswith("-"):
        rest_clean = rest_clean[1:].strip()

    quest_title: Optional[str] = None
    rewards_text: Optional[str] = None

    m_quoted = re.match(r"^['\"](?P<qtitle>[^'\"]{2,120})['\"]\s*(?P<tail>.*)$", rest_clean)
    if m_quoted:
        quest_title = m_quoted.group("qtitle").strip()
        tail = m_quoted.group("tail").strip(" \t,.")
        m_rew = _QUEST_ANN_REWARD_SPLIT_RE.search(tail)
        if m_rew:
            rewards_text = m_rew.group("rewards").strip(" .!")
        elif tail:
            rewards_text = tail.strip(" .!")
    elif rest_clean:
        m_rew = _QUEST_ANN_REWARD_SPLIT_RE.search(rest_clean)
        if m_rew:
            prefix = rest_clean[: m_rew.start()].strip(" \t,:;-.'\"")
            rewards_text = m_rew.group("rewards").strip(" .!")
            if prefix:
                quest_title = prefix
        else:
            # Strip trailing parenthetical / dash reward clauses if present
            m_paren = re.match(r"^(?P<qtitle>.+?)\s*(?:\((?P<rew>[^)]+)\)|[—-]\s*(?P<rew2>.+))$", rest_clean)
            if m_paren:
                cand_rew = (m_paren.group("rew") or m_paren.group("rew2") or "").strip(" .!")
                cand_title = m_paren.group("qtitle").strip(" .!'\"")
                if cand_rew and re.search(r"\b(?:xp|exp|glory|qp|quest\s+points?|gold|coins?|reward)\b", cand_rew, re.IGNORECASE):
                    quest_title = cand_title or None
                    rewards_text = cand_rew
                else:
                    quest_title = rest_clean.strip(" .'\"") or None
            else:
                quest_title = rest_clean.strip(" .'\"") or None

    if quest_title and quest_title.lower() in ("the quest", "a quest", "quest", "their quest", "his quest", "her quest"):
        quest_title = None

    reward_hay = rewards_text or ""
    xp_gained = 0
    glory_gained = 0
    qp_gained = 0
    gold_gained = 0
    if reward_hay:
        m_xp = re.search(r"(\d+)\s*(?:xp|exp|experience(?:\s+points?)?)\b", reward_hay, re.IGNORECASE)
        if m_xp:
            xp_gained = int(m_xp.group(1))
        m_gl = re.search(r"(\d+)\s*(?:glory(?:\s+points?)?)\b", reward_hay, re.IGNORECASE)
        if m_gl:
            glory_gained = int(m_gl.group(1))
        m_qp = re.search(r"(\d+)\s*(?:qp|quest\s+points?)\b", reward_hay, re.IGNORECASE)
        if m_qp:
            qp_gained = int(m_qp.group(1))
        m_gold = re.search(r"(\d+)\s*(?:gold(?:\s+coins?)?|coins?)\b", reward_hay, re.IGNORECASE)
        if m_gold:
            gold_gained = int(m_gold.group(1))

    return {
        "player_name": player_name,
        "quest_title": quest_title,
        "rewards_text": rewards_text,
        "xp_gained": xp_gained,
        "glory_gained": glory_gained,
        "qp_gained": qp_gained,
        "gold_gained": gold_gained,
        "tagged_channel": tagged_channel,
        "format_family": format_family,
        "provenance": "public_quest_announcement_unverified_format",
    }
    for phrase, val in MENTAL_LINES:
        if phrase.lower() in clean:
            return val
    return None


def parse_favor_rank(text: str) -> Optional[dict[str, Any]]:
    """Parse DoD favor rank word from `worth`/`score` output (`damned`=-2500 .. `loved`=+2500)."""
    clean = strip_ansi(str(text or "")).lower()
    if not clean:
        return None
    for line in clean.splitlines():
        if not any(tok in line for tok in ("favor", "deity", "feels", "toward you", "you are")):
            continue
        for idx, rank in enumerate(FAVOR_RANKS):
            if re.search(rf"\b{re.escape(rank)}\b", line):
                approx_score = int(round(-2500 + (idx / max(1, len(FAVOR_RANKS) - 1)) * 5000))
                return {"rank": rank, "rank_index": idx, "approx_score": approx_score}
    return None


def parse_fare_copper(text: str) -> int:
    """Parse coin amounts like '5 gold' or '25 silver' into copper (platinum=500, gold=100, electrum=50, silver=10, copper=1)."""
    clean = strip_ansi(str(text or ""))
    total = 0
    for m in _FARE_RE.finditer(clean):
        amt = int(m.group(1).replace(",", ""))
        unit = m.group(2).lower()
        if unit in ("platinum", "plat", "pp"):
            total += amt * 500
        elif unit in ("gold", "gp"):
            total += amt * 100
        elif unit in ("electrum", "ep"):
            total += amt * 50
        elif unit in ("silver", "sp"):
            total += amt * 10
        else:
            total += amt
    return total


def extract_special_triggers(lines_or_text: str | list[str]) -> list[dict[str, str]]:
    """Extract Cartobot/DoD 'Type <CMD> to ...' interactive prompt commands from room/world output."""
    if isinstance(lines_or_text, str):
        raw_lines = lines_or_text.splitlines()
    else:
        raw_lines = [str(x) for x in lines_or_text]
    found: list[dict[str, str]] = []
    seen_cmds: set[str] = set()
    for line in raw_lines:
        clean = strip_ansi(line).strip()
        if not clean:
            continue
        for m in SPECIAL_TRIGGER_PROMPT_RE.finditer(clean):
            cmd = re.sub(r"\s+", " ", m.group(1).strip().lower())
            if not cmd or cmd in seen_cmds:
                continue
            head_tok = cmd.split()[0].lower()
            if head_tok in TYPE_SKIP_CMDS:
                continue
            seen_cmds.add(cmd)
            purpose = m.group(2).strip()
            found.append(
                {
                    "command": cmd,
                    "purpose": purpose,
                    "hint_text": clean,
                }
            )
    return found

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
    elif res2_type == "bp" and (bp_max > 0 or bp_cur > 0) and res1_max == 0 and res1_cur == 0:
        resource_type = "bp"
        resource_cur = bp_cur
        resource_max = bp_max
    else:
        resource_type = res1_type
        resource_cur = res1_cur
        resource_max = res1_max
    return {
        "res1_type": res1_type,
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


_TWIN_BOX_ROW_RE = re.compile(
    r"^\s*\|\s*(?:/\||\|:)\s*(.*?)\s*\|\:\s*(.*?)\s*\|\:\|\|?\s*$"
)
_CHRONICLE_HEADER_RE = re.compile(
    r"^\s*\|\s*The\s+[Cc]hronicles\s+of\s+the\s+DoD(?:\.\.\.|\s{2,})\s*(.*?)\s*\|\s*$",
    re.IGNORECASE,
)
_HELP_BOX_START_RE = re.compile(
    r"^(?:"
    r"\s*\|?\s*/\|\s*-=.+?=-|"
    r"\s*\|\|:\|.*\|:\|\|?|"
    r"\s*\|\s*The\s+[Cc]hronicles\s+of\s+the\s+DoD(?:\.\.\.|\s{2,})|"
    r"\s*-=[A-Za-z0-9' _\-]+=-"
    r")",
    re.IGNORECASE,
)
_HELP_BOX_END_RE = re.compile(
    r"^\s*(?:'----`?|`-{15,}'?|\(\)_{15,}\)?)\s*$"
)
_HELP_BOX_TOP_LEADER_RE = re.compile(
    r"^\s*(?:"
    r"_{20,}|"
    r"\.-{15,}\.|"
    r"_{15,}\s{1,6}_{15,}|"
    r"__/[\s_/]{10,}\\/[\s_/]{10,}\\__|"
    r"\(\)_{15,}\)?"
    r")\s*$"
)


def is_boxed_help_line(text: str) -> bool:
    """Return True if *text* matches any SMAUG twin-panel box or Chronicles parchment frame."""
    clean = strip_ansi(text or "").strip()
    if not clean:
        return False
    return bool(
        _HELP_BOX_START_RE.match(clean)
        or _HELP_BOX_TOP_LEADER_RE.match(clean)
        or _HELP_BOX_END_RE.match(clean)
        or _TWIN_BOX_ROW_RE.match(clean)
        or _CHRONICLE_HEADER_RE.match(clean)
    )


def normalize_boxed_help_text(plain_text: str) -> str:
    """Unbox SMAUG twin-panel spell boxes and Chronicles parchment scrolls cleanly."""
    lines = strip_ansi(str(plain_text or "")).splitlines()
    if not lines:
        return ""

    twin_rows: list[tuple[str, str]] = []
    twin_hits = 0
    chronicle_title: Optional[str] = None
    chronicle_rows: list[str] = []
    chronicle_hits = 0

    for ln in lines:
        m_twin = _TWIN_BOX_ROW_RE.match(ln)
        if m_twin:
            twin_hits += 1
            twin_rows.append((m_twin.group(1).strip(), m_twin.group(2).strip()))
            continue
        m_chr_hdr = _CHRONICLE_HEADER_RE.match(ln)
        if m_chr_hdr:
            chronicle_hits += 1
            chronicle_title = m_chr_hdr.group(1).strip()
            continue
        stripped = ln.strip()
        if stripped.startswith("|") and stripped.endswith("|") and len(stripped) >= 4:
            inner = stripped[1:-1].strip()
            if not (set(inner) <= set("_-=/|\\ ")):
                chronicle_hits += 1
                chronicle_rows.append(inner)

    if twin_hits >= 2:
        left_parts: list[str] = []
        right_parts: list[str] = []
        syntax_accum: list[str] = []
        in_syntax = False
        for left, right in twin_rows:
            if right:
                right_parts.append(right)
            if not left:
                in_syntax = False
                continue
            m_title = re.match(r"^-=(.+?)=-$", left)
            if m_title:
                left_parts.append(m_title.group(1).strip())
                in_syntax = False
                continue
            if left.lower().startswith("syntax:"):
                in_syntax = True
                rest = left[7:].strip()
                if rest:
                    syntax_accum.append(rest)
                continue
            if in_syntax:
                syntax_accum.append(left)
            else:
                left_parts.append(left)
        out_lines: list[str] = []
        if left_parts:
            out_lines.extend(left_parts)
        if syntax_accum:
            out_lines.append("Syntax: " + " ".join(syntax_accum))
        if right_parts:
            if out_lines:
                out_lines.append("")
            out_lines.append(" ".join(right_parts))
        return "\n".join(out_lines).strip()

    if chronicle_hits >= 2 and (chronicle_title or chronicle_rows):
        out_chr: list[str] = []
        if chronicle_title:
            out_chr.append(chronicle_title)
        if chronicle_rows:
            merged_chr: list[str] = []
            for seg in chronicle_rows:
                if merged_chr and merged_chr[-1].endswith("-") and not merged_chr[-1].endswith(" -"):
                    merged_chr[-1] = merged_chr[-1][:-1] + seg
                else:
                    merged_chr.append(seg)
            out_chr.append(" ".join(merged_chr))
        return "\n".join(out_chr).strip()

    return "\n".join(lines).strip()


def is_pager_prompt(text: str) -> bool:
    """True when text is a MUD pagination/more prompt rather than a command-ready prompt."""
    clean = strip_ansi(text).strip()
    if not clean:
        return False
    return bool(PAGER_PROMPT_RE.search(clean))


KNOWN_PLAYER_NAMES: frozenset[str] = frozenset({
    "kid",
    "kidviztrex",
    "cartobot",
    "gangien",
})

_NON_MOB_ENTITY_EXACT: frozenset[str] = frozenset({
    "newbie message board",
    "message board",
    "board",
    "fig",
    "fig suddenly",
    "delicious fig",
    "delicious honeycomb",
    "honeycomb",
    "delicious good berry",
    "good berry",
    "delicious venison steak",
    "venison steak",
    "delicious apple",
    "apple",
    "delicious piece of haggis",
    "piece of haggis",
    "haggis",
    "delicious slice of wayfarer's bread",
    "slice of wayfarer's bread",
    "wayfarer's bread",
    "burnt heart",
    "magical fire",
    "burning fire",
    "campfire",
    "torch",
    "fountain",
    "pool",
    "chest",
    "chest of armor",
    "corpse",
    "someone",
    "something",
    "nothing",
})

_NON_MOB_PREFIX_RE = re.compile(
    r"^(?:(?:a|an|the|some)\s+)?(?:"
    r"delicious\s+|corpse\s+of\s+|pool\s+of\s+|fountain\s+of\s+|"
    r"message\s+board|newbie\s+message\s+board|chest\s+of\s+|"
    r"slice\s+of\s+|piece\s+of\s+|vial\s+filled\s+with\s+|"
    r"heart\s+of\s+|head\s+of\s+|foot\s+of\s+|hand\s+of\s+|"
    r"leg\s+of\s+|arm\s+of\s+|ear\s+of\s+|scalp\s+of\s+"
    r")\b",
    re.IGNORECASE,
)

_NON_MOB_FIXTURE_SUFFIX_RE = re.compile(
    r"(?:^|\b)(?:fountain|chest|altar|shrine|statue|brazier|fireplace|hearth|pedestal|bench|signpost)$",
    re.IGNORECASE,
)

_NON_MOB_TAG_PREFIX_RE = re.compile(r"^(?:\([^)]+\)\s*)+")


def is_non_mob_entity(
    name: Optional[str],
    online_players: Optional[set[str] | frozenset[str] | list[str]] = None,
) -> bool:
    """Return True if *name* is a known player, board, food item, corpse, or fixture rather than a huntable mob."""
    raw = str(name or "").strip()
    if not raw:
        return True
    cleaned = _NON_MOB_TAG_PREFIX_RE.sub("", raw).strip()
    cleaned_no_art = re.sub(r"^(?:a|an|the|some)\s+", "", cleaned, flags=re.IGNORECASE).strip()
    low = cleaned.lower()
    low_no_art = cleaned_no_art.lower()
    if not low_no_art:
        return True
    if low in _NON_MOB_ENTITY_EXACT or low_no_art in _NON_MOB_ENTITY_EXACT:
        return True
    if _NON_MOB_PREFIX_RE.match(cleaned) or _NON_MOB_PREFIX_RE.match(cleaned_no_art):
        return True
    if _NON_MOB_FIXTURE_SUFFIX_RE.search(low_no_art):
        return True
    if "message board" in low or "suddenly" in low_no_art.split()[-1:]:
        return True
    if len(cleaned) > 75 or len(cleaned.split()) >= 10:
        return True
    if ". " in cleaned or "you are carrying" in low or "you kill" in low or "are recorded" in low:
        return True
    if re.match(
        r"^(?:to|is|are|was|were|when|where|while|each|with|from|into|until|however|moreover|if|since|because|although|unless)\s+",
        low,
    ):
        return True
    if low_no_art in KNOWN_PLAYER_NAMES or low in KNOWN_PLAYER_NAMES:
        return True
    first_tok = low_no_art.split()[0]
    if first_tok in KNOWN_PLAYER_NAMES and len(low_no_art.split()) <= 2:
        return True
    if online_players:
        low_players = {str(p or "").strip().lower() for p in online_players if str(p or "").strip()}
        if low_no_art in low_players or low in low_players or first_tok in low_players:
            return True
    return False


_FUSED_BOT_PROMPT_PREFIX_RE = re.compile(
    r"^(\[BOT\|-?\d+/\d+hp\s+\d+/\d+[A-Za-z]+\s+\d+/\d+[A-Za-z]+\s+\d+/\d+mv\s+[^\s\]]+\s+\d+/\d+\s+[^\s\]]+(?:\s+[^\]]*)?\]\s*>)(.+)$",
    re.IGNORECASE,
)
_FUSED_BOT_FPROMPT_PREFIX_RE = re.compile(
    r"^(<BOTF\|-?\d+/\d+hp\s+\d+/\d+[A-Za-z]+\s+\d+/\d+[A-Za-z]+\s+\d+/\d+mv\s+[^\s>]+\s+\d+/\d+\s+[^\s>]+(?:\s+(?:[^<>\r\n]|<#-?\d+>)*)?>)(.+)$",
    re.IGNORECASE,
)
_FUSED_NORMAL_PROMPT_PREFIX_RE = re.compile(
    r"^(\[-?\d+/\d+hp\s+\d+/\d+[A-Za-z]+\s+\d+/\d+mv\s+Room:\s*(?:<#-?\d+>|-?\d+)\s*\]\s*>)(.+)$",
    re.IGNORECASE,
)
_FUSED_TYPE_HELP_START_PREFIX_RE = re.compile(
    r"^(<\s*Type\s+HELP\s+START\s*>)(.+)$",
    re.IGNORECASE,
)


def split_fused_prompt_line(text: str) -> tuple[str, Optional[str]]:
    """Split `<prompt>trailing text` when a prompt was emitted without a newline before the next message."""
    clean = strip_ansi(text).strip()
    if not clean or "%" in clean:
        return clean, None
    for pat in (
        _FUSED_BOT_PROMPT_PREFIX_RE,
        _FUSED_BOT_FPROMPT_PREFIX_RE,
        _FUSED_NORMAL_PROMPT_PREFIX_RE,
        _FUSED_TYPE_HELP_START_PREFIX_RE,
    ):
        m = pat.match(clean)
        if m:
            trailing = m.group(2).strip()
            if trailing:
                return m.group(1).strip(), trailing
    return clean, None


def looks_like_prompt(text: str) -> bool:
    """True if a line has prompt-like framing ([ or < ... hp ... mv ... > / ] >)."""
    clean = strip_ansi(text).strip()
    if not clean or is_pager_prompt(clean):
        return False
    if "%" in clean:
        return False
    if TYPE_HELP_START_PROMPT_RE.match(clean):
        return True
    if STD_NUMERIC_PROMPT_RE.match(clean) or COMBAT_PROMPT_RE.match(clean):
        return True
    if not (clean.startswith("[") or clean.startswith("<")):
        return False
    if not (clean.endswith(">") or clean.endswith("] >") or clean.endswith("]>")):
        head, tail = split_fused_prompt_line(clean)
        if tail is not None and head:
            return True
        return False
    low = clean.lower()
    return ("hp" in low) and ("mv" in low)


def extract_keywords(keyword_str: str) -> list[str]:
    tokens: list[str] = []
    for m in KEYWORD_TOKEN_RE.finditer(keyword_str):
        tok = next((g for g in m.groups() if g is not None), "")
        tok = tok.strip()
        if tok:
            tokens.append(tok)
    return tokens


def _join_hlist_parts(parts: list[str], raw_parts: Optional[list[str]] = None) -> str:
    """Reassemble wrapped `hlist` keyword fragments, unwrapping mid-word quoted splits."""
    if not parts:
        return ""
    out = parts[0].strip()
    for idx in range(1, len(parts)):
        nxt = parts[idx].strip()
        if not nxt:
            continue
        prev_raw = raw_parts[idx - 1] if (raw_parts and idx - 1 < len(raw_parts)) else ""
        had_trailing_space = prev_raw.endswith((" ", "\t"))
        in_open_sq = (out.count("'") % 2) == 1
        in_open_dq = (out.count('"') % 2) == 1
        nxt_head = re.split(r"[\s'\"]", nxt, maxsplit=1)[0]
        # Mid-word wrap inside an open quote when previous line did not end in space
        # and continuation starts with a short fragment (e.g., "'BECKLINEO\nN CASTLE'")
        if (
            not had_trailing_space
            and (in_open_sq or in_open_dq)
            and re.match(r"^[A-Za-z]{1,2}(?:\s|['\"]|$)", nxt_head)
            and out[-1:].isalpha()
        ):
            out = f"{out}{nxt}"
        else:
            out = f"{out} {nxt}"
    return out.strip()


def parse_hlist_block(lines: list[str]) -> tuple[Optional[tuple[int, int]], list[dict[str, Any]], list[str]]:
    level_range: Optional[tuple[int, int]] = None
    entries: list[dict[str, Any]] = []
    unknown: list[str] = []
    pending: Optional[dict[str, Any]] = None

    def flush() -> None:
        nonlocal pending
        if pending is None:
            return
        kw_raw = _join_hlist_parts(pending["parts"], pending.get("raw_parts"))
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
        s_clean = strip_ansi(raw).replace("\n", "")
        s = s_clean.rstrip()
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
            part0_raw = s_clean[m_entry.start(2):]
            pending = {
                "min_level": int(m_entry.group(1)),
                "parts": [m_entry.group(2).strip()],
                "raw_parts": [part0_raw],
            }
            continue
        if pending is not None:
            pending["parts"].append(s.strip())
            pending["raw_parts"].append(s_clean)
        else:
            unknown.append(s.strip())

    flush()
    return level_range, entries, unknown


_SLIST_INLINE_LEVEL_RE = re.compile(
    r"^\s*Level\s+(\d+)\s*:\s*(?=(?:Spell|Skill|Weapon|Tongue|Trap)\s*:)",
    re.IGNORECASE,
)
_SLIST_NEW_RECORD_RE = re.compile(
    r"^(?:"
    r"SPELL\s*(?:&\s*)?SKILL\s*LIST|"
    r"[-=_]{3,}|"
    r"Level\s+\d+\s*:?\s*$|"
    r"(?:Level\s+\d+\s*:\s*)?(?:Spell|Skill|Weapon|Tongue|Trap)\s*:|"
    r"(?:Spell|Skill|Weapon|Tongue|Trap)\s+\d+:"
    r")",
    re.IGNORECASE,
)


def _unwrap_slist_lines(lines: list[str]) -> list[str]:
    """Reassemble 80-col hard-wrapped DoD `slist` fragments without merging separate entries."""
    rebuilt_raw: list[str] = []
    for raw in lines:
        clean = strip_ansi(raw).rstrip("\r\n")
        st = clean.strip()
        if not st:
            continue
        if not rebuilt_raw:
            rebuilt_raw.append(clean)
            continue

        prev_raw = rebuilt_raw[-1]
        prev_st = prev_raw.strip()

        prev_is_complete = bool(
            SLIST_DECOR_RE.match(prev_st)
            or SLIST_LEVEL_HDR_RE.match(prev_st)
            or (
                SLIST_ENTRY_RE.search(prev_st)
                and prev_st.endswith(")")
            )
            or (
                SLIST_DETAIL_ENTRY_RE.search(prev_st)
                and not re.search(r"MinPo?s?:?$", prev_st, re.IGNORECASE)
            )
        )
        cur_is_new_record = bool(_SLIST_NEW_RECORD_RE.match(st))

        should_join = False
        if not prev_is_complete and not cur_is_new_record:
            should_join = True
        elif re.match(r"^(?:urrent:|Max:|MinPos:|s:|el\s+\d+\b|ell:|\((?:evasive|defensive|aggressive|berserk)\)$)", st, re.IGNORECASE):
            should_join = True
        elif re.search(r"MinPo?s?:?$", prev_st, re.IGNORECASE) and not cur_is_new_record:
            should_join = True

        if should_join:
            is_format_b_context = bool(
                SLIST_ENTRY_RE.search(prev_st)
                or SLIST_ENTRY_RE.search(st)
                or re.search(r"\(\d+%\)", st)
            )
            mid_word_break = (
                (not is_format_b_context)
                and not prev_raw[-1:].isspace()
                and not clean[:1].isspace()
                and prev_raw[-1:].isalnum()
                and clean[:1].isalpha()
            )
            if mid_word_break:
                rebuilt_raw[-1] = prev_raw + clean
            else:
                rebuilt_raw[-1] = prev_raw.rstrip() + " " + clean.lstrip()
        else:
            rebuilt_raw.append(clean)

    return [r.strip() for r in rebuilt_raw if r.strip()]


def parse_slist_block(class_name: str, lines: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    plain_lines = _unwrap_slist_lines(lines)
    entries: list[dict[str, Any]] = []
    unknown: list[str] = []

    # Format A: Real DoD `slist` / `slist <lo> <hi>` / `HELP SLIST` lines (or `Level N: Skill: ... Max: ...`)
    if any(SLIST_DETAIL_ENTRY_RE.search(l) for l in plain_lines):
        current_level = 1
        for line in plain_lines:
            if SLIST_DECOR_RE.match(line):
                continue
            m_lvl = SLIST_LEVEL_HDR_RE.match(line)
            if m_lvl:
                current_level = int(m_lvl.group(1))
                continue
            parse_target = line
            m_inline = _SLIST_INLINE_LEVEL_RE.match(line)
            if m_inline:
                current_level = int(m_inline.group(1))
                parse_target = line[m_inline.end():].strip()
            matches = list(SLIST_DETAIL_ENTRY_RE.finditer(parse_target))
            if not matches:
                unknown.append(line)
                continue
            for m in matches:
                sk_type = m.group(1).strip().title()
                sk_name = m.group(2).strip()
                has_cur = m.group(3) is not None
                cur_pct = int(m.group(3)) if has_cur else None
                max_pct = int(m.group(4))
                min_pos = m.group(5).strip().lower() if m.group(5) else None
                req_style = m.group(6).strip().lower() if m.group(6) else None
                entries.append(
                    {
                        "class": class_name,
                        "type": sk_type,
                        "level": current_level,
                        "name": sk_name,
                        "adept_pct": max_pct,
                        "current_pct": cur_pct,
                        "min_pos": min_pos,
                        "required_style": req_style,
                        "has_current": has_cur,
                    }
                )
        return entries, unknown

    # Format B: Wrapped `Spell 1: armor (95%)` class progression lines
    joined = " ".join(plain_lines)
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
                "current_pct": None,
                "min_pos": None,
                "required_style": None,
                "has_current": False,
            }
        )

    if not entries:
        return [], plain_lines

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
    """Parse `look in <container>` output (`a chest of armor contains:` + `(N) item` or plain lines)."""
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
        if s.lower().rstrip(".") == "nothing":
            continue
        if container_name is not None and not looks_like_prompt(s) and not s.lower().endswith("is empty."):
            items.append({"count": 1, "name": s})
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
        self._slist_level: int = 1
        self._slist_buffer: str = ""
        self._corpse_pending: Optional[dict[str, Any]] = None

    def set_slist_context(self, class_name: str) -> None:
        self.flush_pending()
        self.mode = "slist"
        self._slist_class = class_name
        self._slist_level = 1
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
            kw_str = _join_hlist_parts(
                self._hlist_pending["parts"],
                self._hlist_pending.get("raw_parts"),
            )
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
        buf = self._slist_buffer.strip()
        if not buf:
            self._slist_buffer = ""
            return events

        m_inline = _SLIST_INLINE_LEVEL_RE.match(buf)
        if m_inline:
            self._slist_level = int(m_inline.group(1))
            buf = buf[m_inline.end():].strip()

        # Prefer real DoD `Spell: name Current: C Max: M [MinPos: pos [(style)]]` format when present
        detail_matches = list(SLIST_DETAIL_ENTRY_RE.finditer(buf))
        if detail_matches:
            for m in detail_matches:
                sk_type = m.group(1).strip().title()
                sk_name = m.group(2).strip()
                has_cur = m.group(3) is not None
                cur_pct = int(m.group(3)) if has_cur else None
                max_pct = int(m.group(4))
                min_pos = m.group(5).strip().lower() if m.group(5) else None
                req_style = m.group(6).strip().lower() if m.group(6) else None
                events.append(
                    ParsedEvent(
                        kind="slist_entry",
                        plain=m.group(0),
                        raw_ansi=m.group(0),
                        data={
                            "class_name": self._slist_class or "Unknown",
                            "entry_type": sk_type,
                            "min_level": int(self._slist_level or 1),
                            "name": sk_name,
                            "learned_pct": max_pct,
                            "current_pct": cur_pct,
                            "max_pct": max_pct,
                            "min_pos": min_pos,
                            "required_style": req_style,
                            "has_current": has_cur,
                        },
                    )
                )
            consumed_end = detail_matches[-1].end()
            self._slist_buffer = buf[consumed_end:].lstrip()
            return events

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
                        "current_pct": None,
                        "max_pct": int(m.group(4)),
                        "min_pos": None,
                        "required_style": None,
                        "has_current": False,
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
            raw_align = m.group(11).strip()
            data: dict[str, Any] = {
                "format": "bot_standard",
                "in_combat": False,
                "hp_cur": int(m.group(1)),
                "hp_max": int(m.group(2)),
                **_bot_prompt_resource_fields(m),
                "mv_cur": int(m.group(9)),
                "mv_max": int(m.group(10)),
                "xp_cur": int(m.group(12)),
                "xp_needed": int(m.group(13)),
                "time_of_day": m.group(14),
            }
            if re.fullmatch(r"-?\d+", raw_align):
                data["alignment"] = int(raw_align)
            else:
                data["alignment_label"] = raw_align.lower()
            if tail:
                m_room = re.search(r"\bRoom:\s*(?:<#(-?\d+)>|(-?\d+)\b)", tail, re.IGNORECASE)
                if m_room:
                    rv_raw = m_room.group(1) if m_room.group(1) is not None else m_room.group(2)
                    data["room_vnum"] = int(rv_raw)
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
            raw_align_f = m.group(11).strip()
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
                "xp_cur": int(m.group(12)),
                "xp_needed": int(m.group(13)),
                "time_of_day": m.group(14),
                "opponent_condition": opp_cond,
            }
            if re.fullmatch(r"-?\d+", raw_align_f):
                data_f["alignment"] = int(raw_align_f)
            else:
                data_f["alignment_label"] = raw_align_f.lower()
            if tail:
                m_room = re.search(r"\bRoom:\s*(?:<#(-?\d+)>|(-?\d+)\b)", tail, re.IGNORECASE)
                if m_room:
                    rv_raw = m_room.group(1) if m_room.group(1) is not None else m_room.group(2)
                    data_f["room_vnum"] = int(rv_raw)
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
            rv_norm = m.group(8) if m.group(8) is not None else m.group(9)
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
                    "room_vnum": int(rv_norm),
                },
            )

        m = COMBAT_PROMPT_RE.match(s)
        if m:
            raw_align_c = m.group(9).strip()
            data_c: dict[str, Any] = {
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
                "time_of_day": m.group(10),
            }
            if re.fullmatch(r"-?\d+", raw_align_c):
                data_c["alignment"] = int(raw_align_c)
            else:
                data_c["alignment_label"] = raw_align_c.lower()
            return ParsedEvent(
                kind="prompt_combat",
                plain=s,
                raw_ansi=raw_ansi,
                data=data_c,
            )

        m = STD_NUMERIC_PROMPT_RE.match(s)
        if m:
            data_sn: dict[str, Any] = {
                "format": "standard_numeric",
                "in_combat": False,
                "hp_cur": int(m.group(1)),
                "hp_max": int(m.group(2)),
                "resource_cur": int(m.group(3)),
                "resource_max": int(m.group(4)),
                "resource_type": normalize_resource_label(m.group(5)),
                "mv_cur": int(m.group(6)),
                "xp_cur": int(m.group(8)),
                "xp_needed": int(m.group(9)),
            }
            if m.group(7) is not None:
                data_sn["mv_max"] = int(m.group(7))
            raw_align_sn = (m.group(10) or "").strip()
            if raw_align_sn:
                if re.fullmatch(r"-?\d+", raw_align_sn):
                    data_sn["alignment"] = int(raw_align_sn)
                else:
                    data_sn["alignment_label"] = raw_align_sn.lower()
            if m.group(11) is not None:
                data_sn["time_of_day"] = m.group(11).strip()
            return ParsedEvent(
                kind="prompt_standard",
                plain=s,
                raw_ansi=raw_ansi,
                data=data_sn,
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

        if TYPE_HELP_START_PROMPT_RE.match(s):
            return ParsedEvent(
                kind="prompt_standard",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "format": "starter_help_banner",
                    "in_combat": False,
                },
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
                raw_no_nl = plain.replace("\n", "")
                self._hlist_pending = {
                    "min_level": int(m_entry.group(1)),
                    "parts": [m_entry.group(2).strip()],
                    "raw_parts": [raw_no_nl[m_entry.start(2):]],
                    "raw_ansi": raw_ansi,
                }
                return flushed
            elif self._hlist_pending is not None:
                self._hlist_pending["parts"].append(stripped)
                self._hlist_pending.setdefault("raw_parts", []).append(plain.replace("\n", ""))
                self._hlist_pending["raw_ansi"] += "\n" + raw_ansi
                return []

        if self.mode == "slist":
            if SLIST_DECOR_RE.match(stripped):
                return []
            m_slvl = SLIST_LEVEL_HDR_RE.match(stripped)
            if m_slvl:
                self._slist_level = int(m_slvl.group(1))
                return []
            if self._slist_buffer or SLIST_ANY_RE.search(stripped):
                self._slist_buffer = (self._slist_buffer + " " + stripped).strip()
                evts = self._drain_slist_buffer(force=False)
                if not self._slist_buffer:
                    self.mode = "normal"
                return evts
            self.mode = "normal"

        if SLIST_DECOR_RE.match(stripped):
            self.mode = "slist"
            self._slist_level = 1
            return []
        m_slvl0 = SLIST_LEVEL_HDR_RE.match(stripped)
        if m_slvl0:
            self.mode = "slist"
            self._slist_level = int(m_slvl0.group(1))
            return []
        if SLIST_ANY_RE.search(stripped):
            self.mode = "slist"
            self._slist_buffer = stripped
            evts = self._drain_slist_buffer(force=False)
            if not self._slist_buffer:
                self.mode = "normal"
            return evts

        # Detect twin-panel help boxes and Chronicles parchment scrolls passively
        # even when issued outside an explicit CommandGate `help` capture.
        if _HELP_BOX_START_RE.match(stripped) or (
            self.mode == "normal" and _HELP_BOX_TOP_LEADER_RE.match(stripped)
        ):
            self.mode = "help_text"
            return flushed + [
                ParsedEvent(
                    kind="help_text",
                    plain=stripped,
                    raw_ansi=raw_ansi,
                    data={"boxed_help": True},
                )
            ]

        if self.mode == "help_text":
            # Break out immediately if an asynchronous combat/world event arrives
            if (
                PLAYER_DEATH_RE.match(stripped)
                or MOB_DEAD_RE.match(stripped)
                or EXITS_DISPLAY_RE.match(stripped)
                or INCOMING_HIT_RE.match(stripped)
                or OUTGOING_HIT_RE.match(stripped)
                or INCOMING_DIRECT_HIT_RE.match(stripped)
                or OUTGOING_DIRECT_HIT_RE.match(stripped)
            ):
                self.mode = "normal"
            else:
                if _HELP_BOX_END_RE.match(stripped):
                    self.mode = "normal"
                return flushed + [
                    ParsedEvent(
                        kind="help_text",
                        plain=stripped,
                        raw_ansi=raw_ansi,
                        data={"boxed_help": True},
                    )
                ]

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
        clean_v = re.sub(r"[*_\s]+", " ", str(verb or "")).strip().lower()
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
            trailing = (m_lvl.group(3) or "").strip()
            if not lvl_num and trailing:
                m_trail = re.search(
                    r"(?:welcome\s+to|advance\s+to|now|raised\s+to)\s+level\s+(\d+)",
                    trailing,
                    re.IGNORECASE,
                )
                if m_trail:
                    lvl_num = m_trail.group(1)
            if lvl_num:
                lvl_data["level"] = int(lvl_num)
            if trailing:
                lvl_data.update(parse_level_gain_text(trailing))
            return ParsedEvent(kind="level_up", plain=s, raw_ansi=raw_ansi, data=lvl_data)

        if LEVEL_GAIN_RE.match(s):
            g_data = parse_level_gain_text(s)
            if g_data:
                return ParsedEvent(kind="level_up_gains", plain=s, raw_ansi=raw_ansi, data=g_data)

        qa_data = parse_quest_announcement_line(s)
        if qa_data is not None:
            return ParsedEvent(kind="quest_announcement", plain=s, raw_ansi=raw_ansi, data=qa_data)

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

        m = CORPSE_DROP_GROUND_RE.match(s)
        if m:
            return ParsedEvent(
                kind="combat_loot_drop_ground",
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

        m_flee_acid = re.match(
            r"^In an attempt to flee,\s+(.+?)\s+squirts\s+a\s+blast\s+of\s+(acid|fire|poison|frost|lightning)[.!]?$",
            s,
            re.IGNORECASE,
        )
        if m_flee_acid:
            atk_mob = m_flee_acid.group(1).strip()
            elem = m_flee_acid.group(2).strip().lower()
            return ParsedEvent(
                kind="combat_incoming",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "category": "incoming_hit",
                    "attacker": atk_mob,
                    "target": "player",
                    "attack": f"{elem} blast",
                    "verb": "squirts",
                    "amount": None,
                    "amount_known": False,
                    "special_attack": elem,
                },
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
            raw_mob_nm = re.sub(r"\s+suddenly$", "", m.group(1).strip(), flags=re.IGNORECASE)
            if not is_non_mob_entity(raw_mob_nm):
                dir_val = m.group(2) or m.group(3) or m.group(4) or m.group(5) or ""
                return ParsedEvent(
                    kind="combat_arrival",
                    plain=s,
                    raw_ansi=raw_ansi,
                    data={"mob": raw_mob_nm, "direction": dir_val.lower()},
                )

        m = MOB_DEPARTURE_RE.match(s)
        if m:
            return ParsedEvent(
                kind="mob_departure",
                plain=s,
                raw_ansi=raw_ansi,
                data={"mob": m.group(1).strip(), "direction": m.group(2).lower()},
            )

        m = FOE_FLED_RE.match(s)
        if m:
            flee_mob = m.group(1).strip()
            if flee_mob.lower() != "you" and not is_non_mob_entity(flee_mob):
                return ParsedEvent(
                    kind="mob_fled",
                    plain=s,
                    raw_ansi=raw_ansi,
                    data={"mob": flee_mob},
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
            elif m.group(18) and m.group(19):
                r_type, r_target, r_actor, r_eff = "saving_throw", m.group(18).strip(), "player", (m.group(20).strip() if m.group(20) else None)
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
            skill_hint = (
                m.group(1) or m.group(2) or m.group(3) or m.group(4) or m.group(6) or m.group(7) or m.group(8) or ""
            ).strip() or None
            target_hint = m.group(9).strip() if m.group(9) else None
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

        if RECALL_MENU_LINE_RE.match(s):
            return ParsedEvent(
                kind="command_output",
                plain=s,
                raw_ansi=raw_ansi,
                data={"category": "recall_menu"},
            )

        m_prac = SKILL_PRACTICE_RE.match(s)
        if m_prac:
            return ParsedEvent(
                kind="skill_practice",
                plain=s,
                raw_ansi=raw_ansi,
                data={
                    "skill": m_prac.group(1).strip().lower(),
                    "pct": int(m_prac.group(2)) if m_prac.group(2) else None,
                },
            )

        if STATUS_OUTPUT_LINE_RE.match(s) or parse_mental_state_line(s) is not None:
            return ParsedEvent(
                kind="command_output",
                plain=s,
                raw_ansi=raw_ansi,
                data={"category": "status_output"},
            )

        if AMBIENT_ROOM_RE.match(s):
            return ParsedEvent(
                kind="room_ambient",
                plain=s,
                raw_ansi=raw_ansi,
                data={},
            )

        if TRANSPORT_DOCK_RE.search(s):
            return ParsedEvent(
                kind="transport_docked",
                plain=s,
                raw_ansi=raw_ansi,
                data={"docked": True},
            )

        if TRANSPORT_WAIT_RE.search(s):
            return ParsedEvent(
                kind="transport_wait",
                plain=s,
                raw_ansi=raw_ansi,
                data={"waiting": True},
            )

        m_trig = SPECIAL_TRIGGER_PROMPT_RE.search(s)
        if m_trig:
            cmd = re.sub(r"\s+", " ", m_trig.group(1).strip().lower())
            if cmd and cmd.split()[0].lower() not in TYPE_SKIP_CMDS:
                return ParsedEvent(
                    kind="room_special_trigger",
                    plain=s,
                    raw_ansi=raw_ansi,
                    data={"command": cmd, "purpose": m_trig.group(2).strip()},
                )

        if COMMAND_FAILURE_LINE_RE.match(s):
            return ParsedEvent(
                kind="command_failure",
                plain=s,
                raw_ansi=raw_ansi,
                data={"reason": s},
            )

        if LIGHT_OUT_RE.search(s):
            return ParsedEvent(
                kind="light_out",
                plain=s,
                raw_ansi=raw_ansi,
                data={"plain": s},
            )

        if HALLUC_RE.search(s):
            return ParsedEvent(
                kind="hallucination",
                plain=s,
                raw_ansi=raw_ansi,
                data={"plain": s},
            )

        if FUMBLE_RE.search(s):
            return ParsedEvent(
                kind="fumble",
                plain=s,
                raw_ansi=raw_ansi,
                data={"plain": s},
            )

        m = MOB_BENIGN_PRESENCE_RE.match(s)
        if m:
            mob_nm = m.group(1).strip()
            if not is_non_mob_entity(mob_nm):
                return ParsedEvent(
                    kind="mob_presence",
                    plain=s,
                    raw_ansi=raw_ansi,
                    data={"mob": mob_nm},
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
        if m:
            raw_v = m.group(2)
            verb = raw_v.strip("_").strip()
            verb_low = verb.lower()
            amt = self._opt_int_from_groups(m.group(4), m.group(5))
            sev = self._verb_severity_tier(verb)
            has_combat_cue = (
                sev is not None
                or amt is not None
                or (raw_v.startswith("_") and raw_v.endswith("_"))
                or (verb.isupper() and len(verb) >= 3)
            )
            if has_combat_cue and verb_low not in _NON_COMBAT_COPULAS:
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
                        "severity_tier": sev,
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
        if m:
            raw_v = m.group(3)
            verb = raw_v.strip("_").strip()
            verb_low = verb.lower()
            amt = self._opt_int_from_groups(m.group(4), m.group(5))
            sev = self._verb_severity_tier(verb)
            has_combat_cue = (
                sev is not None
                or amt is not None
                or (raw_v.startswith("_") and raw_v.endswith("_"))
                or (verb.isupper() and len(verb) >= 3)
            )
            if has_combat_cue and verb_low not in _NON_COMBAT_COPULAS:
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
                        "severity_tier": sev,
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

        m_give = re.match(
            r"^(.+?)\s+(?:gives|hands|forges)\s+you\s+(.+?)(?:\s+for\s+.+?)?[.!]?$",
            s,
            re.IGNORECASE,
        )
        if m_give:
            return ParsedEvent(
                kind="item_received",
                plain=s,
                raw_ansi=raw_ansi,
                data={"giver": m_give.group(1).strip(), "item": m_give.group(2).strip()},
            )

        if re.match(r"^You say\s+['\"].+['\"][.!]?$", s, re.IGNORECASE):
            return ParsedEvent(
                kind="social_speech",
                plain=s,
                raw_ansi=raw_ansi,
                data={"speaker": "player"},
            )

        if re.match(r"^You bow\b.*[.!]?$", s, re.IGNORECASE):
            return ParsedEvent(
                kind="social_action",
                plain=s,
                raw_ansi=raw_ansi,
                data={"action": "bow"},
            )

        if re.match(
            r"^(?:Hilorex smiles warmly.*|.+?\s+grunts and hammers out a blade\.)$",
            s,
            re.IGNORECASE,
        ):
            return ParsedEvent(
                kind="npc_interaction",
                plain=s,
                raw_ansi=raw_ansi,
                data={},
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

    uncertainty_note = None
    if category in ("player_damage_dealt", "player_damage_received", "healing", "dot_damage") and not amount_known:
        uncertainty_note = "qualitative_verb_only_numeric_damage_unobserved"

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
        "is_exact_numeric": amount_known,
        "uncertainty_note": uncertainty_note,
        "affect_name": str(d.get("affect_name") or "").strip() or None,
        "affect_polarity": str(d.get("affect_polarity") or "").strip() or None,
        "plain": evt.plain,
        "raw_ansi": evt.raw_ansi,
        "is_combat_signal": category != "unknown" or evt.kind in ("combat_condition", "combat_arrival"),
        "data": dict(d),
    }
