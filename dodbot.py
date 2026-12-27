#!/usr/bin/env python3
"""Autonomous explorer/leveler bot for Dawn of Demise (SMAUG), tdod.org:4000.

Goals, in priority order each tick:
  1. survive  (flee / quaff / rest / eat / drink)
  2. fight    (attack mobs in the room that `consider` rates as beatable)
  3. improve  (practice skills on level-up, wear upgrades)
  4. explore  (walk to the nearest unexplored exit, mapping every room)
  5. grind    (when nothing is left to explore, revisit rooms with beatable mobs)

The map is saved to map.json and can be rendered with render_map.py.
"""
import hashlib
import errno
import json
import logging
import logging.handlers
import os
import random
import re
import select
import signal
import socket
import sys
import time
from collections import deque

from quotes import QUOTES

ECHO = "--quiet" not in sys.argv  # mirror MUD traffic to stdout
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
MAP_FILE = os.path.join(HERE, "map.json")
STATE_FILE = os.path.join(HERE, "state.json")
LOG_DIR = os.path.join(HERE, "logs")
SESSION_MAX = 20_000_000    # session.log is cut back to its last SESSION_KEEP bytes
SESSION_KEEP = 4_000_000    # once it passes SESSION_MAX
BOT_LOG_MAX = 5_000_000     # bot.log rolls over to bot.log.1 at this size

DIRS = ["north", "south", "east", "west", "up", "down",
        "northeast", "northwest", "southeast", "southwest"]
REV = {"north": "south", "south": "north", "east": "west", "west": "east",
       "up": "down", "down": "up", "northeast": "southwest",
       "southwest": "northeast", "northwest": "southeast", "southeast": "northwest"}
ABBR = {"n": "north", "s": "south", "e": "east", "w": "west", "u": "up", "d": "down",
        "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest"}

# %R is the room vnum ("<#1609>"): exact room identity, so look-alike rooms
# never get confused
PROMPT = "%R<%h/%Hhp %v/%Vmv %Xtnl>"
FPROMPT = "%R<%h/%Hhp %v/%Vmv %c>"
WEAPON_NAME = re.compile(r"\b(sword|longsword|broadsword|axe|mace|hammer|spear|dagger|club|"
                         r"flail|halberd|scimitar|whip|staff|lance|trident|cleaver|sabre|"
                         r"saber|katana|morning ?star|pike|glaive)\b", re.I)
FOE_NEARLY_DEAD = re.compile(r"almost dead|DYING|leaking guts|covered in blood")
STUN_RE = re.compile(r"leaving you stunned|You are too stunned|You are stunned|You regain consciousness", re.I)
STUN_HOLD = 12      # seconds a stun keeps a fight going though the prompt says otherwise
# "a lantern goes out." The last one went out on the ship at 16:13 on 11-24; it
# landed and walked into the pitch-black Tunnels under Orborlon with 14 spares
# in the bag, unseen until an `equipment` seven minutes later
LIGHT_OUT_RE = re.compile(r"\b(?:lantern|lamp|torch|candle)s? goes out\b", re.I)
PROMPT_RE = re.compile(r"(?:<#-?\d+>\s?)?<(-?\d+)/(\d+)hp (-?\d+)/(\d+)mv ([^>\n]*)>")
VNUM_RE = re.compile(r"^<#(-?\d+)>")  # signed 32-bit
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MOVE_RESULT = (r"^Exits:|pitch black|cannot go that way|is closed|too exhausted|blocks your|"
               r"won't let you|need a boat|can't swim|need to fly|No way|is locked|"
               r"^What\?|^Nah|You are sleeping|You are resting|In your dreams|"
               r"You can't|You cannot|fighting|lose your grip|you slip|not ready to go")
# The lines in a move's answer that are a refusal of it. MOVE_RESULT also ends
# the wait on "fighting", and at 22:44 on 12-25 a lagged `east` into the bank
# was answered by "a thief arrives from the west." and "a stray dog growls at
# someone.  Better leave the room before the fighting starts.": the first line
# went down as the reason, #16893 east was shut until L79, and with no bank
# there was no coin for potions and no ninja round from 23:42 on
MOVE_REFUSAL = re.compile(r"is closed|too exhausted|blocks your|won't let you|need a boat|"
                          r"can't swim|need to fly|No way|is locked|^What\?|^Nah|"
                          r"You can't|You cannot|not ready to go", re.I)
# Exits that only work some of the time (climbing out of a pit): retry, never block.
CHANCE_FAIL = re.compile(r"lose your grip|you slip|fail to climb", re.I)

# Skills a warrior should spend practices on, best first. The wielded weapon's
# own skill goes before all of them (handle_practice). A trainer only takes a
# skill to 20% of the class adept (17% for a warrior); past that it grows by use,
# and a skill at 0% never grows (learn_from_success skips it), so the 0% ones
# below come first: critical strike multiplies melee damage by 1.2-1.7 once it
# is learned at all, pummel hits for min(level, 40) against kick's 1..level, and
# frenzy is a warcry (+5% hp and mv, +3 str, -1 dex for level ticks)
COMBAT_SKILLS = ["critical strike", "pummel", "frenzy", "warmup"]
# warrior attacks trained in easy rounds (combat_skill). From skills.dat: each
# does min(level/2, cap) (blitz 40, headbutt/lunge 35, roundhouse/uppercut 30,
# elbow/punt/shoulder 25, jab 20); punch 1..level; bash 1..level and sits the
# foe down for 2 rounds (19 beats of lag, not 8). All usable in standard style
TRAIN_ATTACKS = ["blitz", "headbutt", "lunge", "roundhouse", "uppercut", "elbow",
                 "punt", "shoulder", "jab", "punch", "bash"]
# after PRACTICE_ORDER every other skill on the list gets its session too (one
# session reaches the trainer's cap; a 0% skill can't grow by use): the weapon
# skills for a weapon swap, doorbash, dual wield, the styles. Not these:
NO_PRACTICE = {"common", "drow", "dwarven", "elvish", "gith", "goblin", "halfling",
               "ogre", "orcish", "pixie"}
PRACTICE_ORDER = COMBAT_SKILLS + ["long blades", "search", "climb", "parry", "enhanced damage", "kick", "dodge",
                  "second attack", "third attack", "fourth attack", "disarm",
                  "grip", "bash", "rescue", "standard style", "aggressive style"]
# Never attack these (tutorial helpers, trainers).
SPEECH_LINE = re.compile(r"^(?:<[^>]*>)?[A-Za-z][\w ,'-]*? (?:says|asks|exclaims|yells|shouts|whispers|"
                         r"tells you|sings|screams)\b,? ['\"]")
NEVER_ATTACK = re.compile(r"hilorex|gurg|oleidon|skills master|guildmaster|"
                          r"shopkeeper|banker|healer|postmaster|"
                          # the sewers' mischievous rats run off wounded, come back,
                          # and their bites give a fever (no regen, mental state
                          # climbing to 40) for 50-77 hp a fight and no kill (11-14)
                          r"mischievous rat", re.I)
# likely good-aligned mobs by name: killing good things lowers alignment
GOOD_HINT = re.compile(r"\b(little (girl|boy)|girl|boy|child|children|kid|maiden|priest|priestess|"
                       r"nun|monk|acolyte|pilgrim|sprite|fairy|faerie|pixie|unicorn|angel|"
                       r"deer|fawn|doe|squirrel|rabbit|bunny|dove|swan|dryad|nymph|"
                       r"lamb|kitten|puppy|butterfly|hermit|villager|farmer|peasant|"
                       r"citizen|townsman|townswoman|milkmaid|shepherd|resident|farm hand|"
                       r"beggar|bard)\b", re.I)
# bystanders not to fear: the traveling merchant (rated 8 at L16) beside the
# little girl and boy in #10552 ("go for it anyways", Gangien 11-10)
FLED_RE = re.compile(r"(?m)^(.+?) leaves (north|south|east|west|up|down|northeast|"
                     r"northwest|southeast|southwest)\.\s*\n\1 flees head over heels!")
HARMLESS_BYSTANDER = re.compile(r"traveling merchant", re.I)
GUARD_RE = re.compile(r"\b(guards?|guardian|sentry|watchman|soldier|militia|captain)\b", re.I)
AFFECT_LINE = re.compile(r"glows with an aura|is engulfed within|is surrounded by|"
                         r"shimmers beneath|is wreathed|flickers|is protected by", re.I)
ARMOUR_NAME = re.compile(r"\b(helmet|helm|shield|buckler|mail|vest|leggings|gauntlets|"
                         r"gloves|jacket|tunic|sleeves|cuirass|skull|boots|cloak|pelt|"
                         r"bracer|robe|ring)\b", re.I)
KEEP_ITEM = re.compile(r"potion|vial|elixir|ration|bread|food|waterskin|flask|canteen|"
                       r"key|scroll|pill|apple|meat|biscuit|bag of holding", re.I)
# whole words only: "a well-wrought iron candlestick" is no well
WATER_SRC = re.compile(r"(?<![\w-])(fountain|spring|well|brook|stream|pond|basin|trough|"
                       r"waterfall|lake|river)(?![\w-])", re.I)
WATER_EXCLUDE = re.compile(r"blood|corpse|acid|lava|poison", re.I)
SCRAP = re.compile(r"(heart|leg|arm|ear|tail|hand|foot|wing|liver|tongue|eye)\b"
                   r".*(?:lying here|on the ground|lies here|is here)", re.I)
# heals cast on us by someone else; the room we're in gets marked as a healer room
HEAL_MSG = re.compile(r"wounds mend|pain ebbs|You feel better|warm feeling fills your body|"
                      r"You feel much better|Your wounds close", re.I)
HEALER_MOB = re.compile(r"Avatar of .*Hilorex|\bhealer\b|\bpriest(ess)?\b|\bcleric\b|"
                        r"\bmedic\b", re.I)
# "Gangien tells you, 'hi'" (possibly glued to the end of a prompt)
TELL_RE = re.compile(r"""^([A-Z][a-z]+) tells you,? ['"](.*)['"]\s*$""")
# chat commands players can send by tell; all start with "!"
TELL_COMMANDS = {
    "quote": "a random historical quote",
    "summary": "my stats: power, exploration and more",
    "cmd": "run a MUD command for you",
}
OWNER_COMMANDS = {"cmd"}  # only the owner (config "owner", default Gangien) may use these
KILL_ANSWER = re.compile(r"they aren't here|not here|kill whom|can't do that here|magical force|"
                         r"not in a safe|a powerful force|peaceful|is dead!!|in your dreams")
REFUSE_RE = re.compile(r"you can't|you cannot|not allowed|you may not|refuses? to|"
                       r"you must not|too peaceful|you'd better not", re.I)
# things in room descriptions that might be opened to find a way onward
GATE_RE = re.compile(r"\b(portcullis|drawbridge|gate|trapdoor|hatch|grate|grating)\b", re.I)
# a room telling us what to do: "Type ENTER to board the airship."
TYPE_RE = re.compile(r"\b[Tt]ype\s+([A-Z][A-Z' ]*[A-Z])\b")
# ...but not help text ("type HELP CAST"), nor anything that could cost us
TYPE_SKIP = {"help", "practice", "prac", "train", "config", "quit", "delete", "password",
             "rent", "retire", "suicide", "drop", "junk", "give", "sell", "sacrifice",
             "remove", "exit", "exits"}
# DoD coins, in copper: 1 gp = 100 cp = 10 sp = 2 ep, 1 pp = 5 gp
COIN_VALUE = {"cp": 1, "copper": 1, "sp": 10, "silver": 10, "ep": 50, "electrum": 50,
              "gp": 100, "gold": 100, "pp": 500, "platinum": 500}
PRICE_RE = re.compile(r"(\d[\d,]*)\s*(cp|sp|ep|gp|pp|copper|silver|electrum|gold|platinum)\b",
                      re.I)
FARE_RE = re.compile(r"""^(?:<[^>]*>)?(\w+) tells you,? .*[Pp]assage to ([A-Z][\w' ]*?) costs """
                     r"""(\d[\d,]*)\s*(\w+)""", re.M)


# What to keep on hand, bought from shops (`list` / `buy`): pattern, how many.
CURE_POISON = r"potion of cure poison"
WANTS = [("bag of holding", r"bag of holding", 1),
         ("scroll of return", r"scroll.*\b(return|recall)\b|\b(return|recall)\b.*scroll", 4),
         ("scroll of flying", r"scroll.*\bfly", 3),   # 3: Ouranos' way up (12-18)
         ("scroll of identify", r"scroll.*\bidentif", 3),
         # poison quarters hp regen and does 6 a tick: a huge spider in the
         # Orborlon tunnels (#1032) poisoned it at 17:4x on 12-07, it lost hp
         # asleep in a healer room and spent 50 minutes and a voyage healing.
         # Blackmoor's #17025 sells these for 16 cp
         ("potion of cure poison", CURE_POISON, 2),
         # spare lights: a lantern burns ~30 min, a yellow dragon's breath burns up
         # the worn one, and the eye of Hilorex comes from the home chest, which
         # the Blackmoor recall (12-14) rarely passes. Blackmoor's #16946 sells
         # them at 3 cp; four in the bag on 12-15 went in ~2 hours
         ("lantern", r"\blantern\b", 4)]
ID_SCROLL = r"scroll.*\bidentif"
# food in a shop's `list` (FOOD_ITEM is looser: it matches "scroll", "leggings")
SHOP_FOOD = re.compile(r"\b(apples?|pears?|peach|banana|grapes|melon|watermelon|apricot|sona|"
                       r"bread|loaf|muffin|cake|donut|pie|cheese|egg|chicken|turkey|rabbit|"
                       r"fish steak|sausage|potato(es)?|carrot|eggplant|pineapple|walnuts|"
                       r"ration|biscuit|meat|stew|haggis|herring|steak|berry|berries|honeycomb|fig)\b", re.I)
ID_GAP = 1800       # seconds between trips to find/buy identify scrolls
# what an identify says (SMAUG style; anything else is kept raw in item_ids)
ID_AFFECT = re.compile(r"Affects (\w[\w ]*?) by (-?\d+)", re.I)
# DoD favor words from `worth`, lowest first (`help favor_levels`): -2500
# (damned) to 2500 (loved), "ignored" is 0, so each step is about 300.
FAVOR_RANKS = ["damned", "hated", "despised", "abandoned", "disowned", "dishonored",
               "disliked", "shunned", "ignored", "tolerated", "liked", "respected",
               "favored", "praised", "honored", "cherished", "loved"]
SHOP_RESERVE = 100      # copper always kept back (food, ferries)
# 12-18: the L56 level-up walked it down from Ouranos to the skills master (who
# had nothing to teach), a food trip bought five iron rations (~20 cp each, the
# whole purse) and the way back up, a 16 cp scroll of flying, was out of reach:
# SHOP_RESERVE held back what was left, 117 cp sat in the bank, and the link
# stayed shut 16 min after three scrolls were bought. Grounded 19:44-20:22.
FLY_RESERVE = 10        # ...but with no scroll of flying in hand, only this: it is the fare
FOOD_SPEND = 12         # a food stop buys up to six, but stops once it has spent this
PRACTICE_CAP = 17       # a trainer teaches to adept x 0.2 (warrior 85): use does the rest
FUMBLE_RE = re.compile(r"pick your nose instead|under a pile of other stuff|"
                       r"just beyond your grasp|^In just a second", re.M)
# SMAUG's mental-state messages and hallucinated objects. Starving for hours in
# Knat on 11-08/09 had it hallucinating; each `look` then showed a random room
# ("Inside a Stone Building" for #1716), and storing those views wiped Hilorex,
# the fountain and the armour chest from the map, so it found no food or chest.
HALLUC_RE = re.compile(r"coming to get you\.\.\. coming to take you away|"
                       r"The ground\.\.\. seems to be squirming|something is terribly wrong|"
                       r"damn little fairies keep laughing|You are everywhere and everything|"
                       r"you can't sit still|You feel the end is near|"
                       r"calm yourself down enough to sleep|^\s*(?:\(\w+\) )?(?:your left hand|"
                       r"the solution to cold fusion|your gravestone|an event horizen|"
                       r"the thermodynamic quantity entropy)\s*$", re.M)
# fewer items worn than this: refit from the chest, hunt armour. 6 left it in 7
# chest items at L23 when a basinet, cloak and boots were still in the chest
GEARED = 9
# lights that burn out: never keep one over a lasting light (20:36 on 11-30 it
# held a torch, then dropped and sacrificed the Eye of Hilorex as "swapping")
BURNABLE_LIGHT = re.compile(r"\b(?:torch|candle|lantern|taper)\b", re.I)
# identify's wear location -> (equipment label, how many fit): armour_hunt grinds
# loot for the empty ones. Rebuilt to 11 items after the Yigos death on 11-08 it
# still had no shield, cloak, sleeves or boots, and 9 counted as geared
SLOTS = {"finger": ("on finger", 2), "neck": ("around neck", 2), "body": ("on body", 1),
         "head": ("on head", 1), "legs": ("on legs", 1), "feet": ("on feet", 1),
         "hands": ("on hands", 1), "arms": ("on arms", 1), "shield": ("as shield", 1),
         "about": ("about body", 1), "waist": ("about waist", 1),
         "wrist": ("around wrist", 2), "hold": ("held", 1), "eyes": ("on eyes", 1),
         "light": ("as light", 1)}   # "<used as light>" (Gangien: a slot to fill)
LIGHT_ITEM = re.compile(r"\b(torch|lantern|lamp|candle)\b", re.I)
# DoD says "You are really hungry." and "You are starving to death.": the old
# exact "You are hungry"/"You are STARVING" tests missed both, and it starved
# into hallucinations on 11-09
# score's mental-state line (SMAUG do_score, mental_state / 10). Each tick it mends
# a little only while hunger and thirst are both above 1, most while resting
MENTAL_LINES = [("You are completely messed up", -100), ("You are barely conscious", -100),
                ("You can barely keep your eyes open", -90), ("You are extremely drowsy", -80),
                ("You feel very unmotivated", -70), ("You feel sedated", -60),
                ("You feel sleepy", -50), ("You feel tired", -40), ("You could use a rest", -30),
                ("You feel a little under the weather", -20), ("You feel fine", -10),
                ("You feel great", 0), ("You feel energetic", 10), ("Your mind is racing", 20),
                ("You can't think straight", 30), ("Your mind is going 100 miles an hour", 40),
                ("You are high as a kite", 50), ("Your mind and body are slipping apart", 60),
                ("Reality is slipping away", 70),
                ("You have no idea what is real, and what is not", 80),
                ("You feel immortal", 90), ("You are a Supreme Entity", 100)]
HUNGRY_RE = re.compile(r"You are (?:\w+ )?hungry|You are STARVING|starving to death|famished", re.I)
STARVING_RE = re.compile(r"You are STARVING|starving to death", re.I)
THIRSTY_RE = re.compile(r"You are (?:\w+ )?thirsty|DYING of THIRST|parched|dying of thirst", re.I)
PARCHED_RE = re.compile(r"DYING of THIRST|dying of thirst", re.I)
BANK_KEEP = 300         # copper carried when banking; the rest goes in the bank
BANK_RE = re.compile(r"\bbanker\b|\bbank teller\b|\bteller\b", re.I)
COIN_WORD = {"pp": "platinum", "gp": "gold", "ep": "electrum", "sp": "silver", "cp": "copper"}
# Water, food and healing trips may pass rooms quarantined after deaths when
# there's no other way: being cut off from them is worse than the risk.
SURVIVAL_TRIPS = {"water", "food", "healing", "regear", "weapon"}
SEARCH_GAP = 600        # hidden-exit search: one room per 10 minutes at most
SEARCH_PASSES = 3       # ...and no room searched more than 3 times
PAID_PATROL_GAP = 480   # on a mainland stay: rooms of areas that just paid
PATROL_GAP = 1800       # idle: walk to rooms not seen for 30 minutes to find respawns
# brave areas (the sewers) count as dry after BRAVE_DRY_GAP seconds without a
# kill there worth BRAVE_PAID_XP, and are left alone for BRAVE_DRY_REST
BRAVE_PAID_XP = 3000
# a stay pays while the prompt's tnl falls this much per MAINLAND_GAP: at L36 the
# Matriarch's kill message fell to ~500-1400 xp (repeat kills) while damage xp
# kept the tower paying ~350k an hour, and the 3000-xp kill test ended the stay
# as dry (06:46 on 12-01) for a 3-hour cooldown
STAY_PAY_XP = 30000
CAPPED_KILLS = 9           # an earner killed this often ends the stay (and starts rotation)
ROTATE_NEAR = 5            # ...unless this few new kinds would push it off the list
HARD_CAP = 13              # ...and from this many kills, whatever its place
# 12-03: at L39 the boar is nearly the only earner, paying v*(20-n)/20 (halved
# from n=11). With ~11 min a boar and ~25 min for a home rotation, ending at 9
# kills earns ~7.2v per 124 min against ~8.4v per 168 min at 13 (+15%/hour)
# one capped earner among several fresh ones: at 22:48 on 12-07 a ninth large
# spider ended a stay 2 minutes in (fare + scroll + 35 min); the next stay's
# other tunnel kinds paid 126-145k a fight. End only once pay stops this long
CAPPED_FAR_GAP = 15 * 60
CAPPED_GAP = 30 * 60      # a stay with capped earners ends after this long under STAY_PAY_XP
# 12-18: neither gap ever ran out in Ouranos. Its four dwarves are four vnums
# (three of them die as "a dwarven villager"), killed in turn, so one of them
# always paid 30k inside 15 min: at 18:37 the cleaner was at x16 (15-23k a fight,
# 387k fresh), the cook x14 and the drunk x12 (~55k), the muffin woman x9 (215k),
# and the stay had run 4.4 h at under half its fresh rate. A stay now also ends
# once its earners, counted by room line (linekills), are down to WORN_PAY of
# their fresh pay for the next kill: about three of four past the 11-kill halving.
# Only with WORN_MIN_CP for the way back (fare, scroll home, flying scrolls)
WORN_PAY = 0.3
WORN_MIN_CP = 120
# 12-18 (later): the kill list holds 15 kinds, not 25, and a dozen 0-xp kinds it
# has beaten dozens of times stand within 40 steps of Blackmoor Square (ogre,
# ogre mage, nomad, monk, elephant, merchant: nine died in 7 min at 19:40, and
# dropped ~240 cp). Killing those that are off the list pushes the earners off
# it with no voyage: a filler sweep from SWEEP_PAY. The trip home is kept for a
# stay still under WORN_PAY after WORN_HOME of sweeping
SWEEP_PAY = 0.6
SWEEP_STEPS = 80
WORN_HOME = 40 * 60
WORN_SPAN = 90 * 60         # a line not killed for this long isn't part of the stay's pay
# 12-19: with Ouranos' dwarves on avoid_mobs (10:38) nothing new went on the
# kill list between foreman rounds: about 14 kinds in the loop and 16 places on
# the list, so he was never pushed off it. He was killed 14 times running from
# 11:14 and paid 109k at 13:37 and 13:49 (fresh: ~800k), until a patrol of
# Orborlon's tunnels and the plains townsfolk dropped him by chance. The dwarves
# are back as fillers (killed only while off the list), but a kind that pays
# nothing must not hold up a round: none inside FILLER_LEAD of one coming due,
# and one rated stronger than us (the dwarves, ~70 hp a fight) only with
# FILLER_HP of our hp to spare over the round's min_hp
# 12-24: gear wears (fight.c damage_obj: armour loses a point of its AC value
# on some of the hits that land, and is scrapped at 0) and nothing ever mended
# it. At L76 the elven shield, 6 points new, read "in need of repair" at 3, and
# shield block is the first of the three rolls that stop 99% of the foreman's
# swings. Orun in Blackmoor (#16948, config repair_room) mends armour and
# weapons that are carried, not worn, for a tenth of the item's price a point
REPAIR_COND = re.compile(r"need of repair|badly worn|worthless|almost broken", re.I)
REPAIR_GAP = 20 * 60        # between tries (2 h until 12-25: the ninja leader
                            # takes a point off the shield every three fights)
# worse than "in need of repair": no round fight until it is mended
REPAIR_BAD = re.compile(r"great need|dire need|badly worn|worthless|almost broken", re.I)
REPAIR_STEPS = 60           # how far to walk for it
# The stomach (misc.c do_quaff, do_drink): a potion is refused, in a fight too
# ("Your stomach cannot contain any more."), from thirst 48. Each one drunk
# adds 1, a fountain sets 50 whatever it was (deliberately: "so you could just
# continually drink from potions and fountains. Now it's fixed"), and a tick
# (70 s) takes 1 off half the time. At 16:08 on 12-25 the round's walk drank
# at the square's fountain and both potions of the ninja leader fight were
# refused at 579/1349
THIRST_CAP = 48
THIRST_DECAY = 210          # seconds a point (the mean is 140: err on the full side)
POTION_ROOM = 4             # potions that must still fit when a potion round sets out
# ...and fullness 48 refuses them as well: a meal eaten to "You are full." can
# end on it (six eggs at 19:52 on 12-25, 8 a piece), and a Half-Troll's next
# hunger point (4 off, half the ticks) clears it. That refusal was booked as
# thirst 48, which takes 14 minutes to run down to four potions' room
FOOD_BLOCK = 280            # seconds after such a meal, or a refusal laid to it
REPAIR_CP = 3000            # copper to have in hand at the smith's
FILLER_LEAD = 120
FILLER_HP = 0.07
ROUND_BUMP = 10             # pay evidence raises a round mob's count to this at most
BRAVE_DRY_GAP = 2 * 3600
BRAVE_DRY_REST = 6 * 3600
DRY_VOYAGE = False      # sail elsewhere while the brave areas are dry (see try_voyage)
# mainland stays (11-27): at L30 the home isle (#1729's side, ~860 rooms) paid one
# 8k kill in 27 hours, while the mainland past Blackmoor (~1080 rooms) holds most
# of the kinds still worth xp. Sail there when home stops paying and stay fenced
# to the mainland (WorldMap.fence) while kills there keep paying
HOME_ROOM = "1730"          # where a scroll of return lands (Hilorex's isle)
EARNER_SPAN = 24 * 3600     # a kind that paid 3k+ this recently counts as an earner (kill cap)
HOME_DRY_GAP = 2 * 3600     # no kill worth BRAVE_PAID_XP anywhere this long: sail
MAINLAND_GAP = 75 * 60      # no such kill on the mainland this long: walk home
# 24 h from 12-19 (it was 8): at 02:58 the 8 hours ran out on a stay paying 3.6M
# an hour (Ouranos and the foreman rounds), and the trip home, the 20-minute
# rest and the 50 cp fare bought nothing: the kill list is turned over by
# fillers on the mainland now
MAINLAND_MAX = 24 * 3600    # longest single stay
MAINLAND_REST = 3 * 3600    # after a stay, the mainland waits this long
MAINLAND_DRY_REST = 45 * 60 # ... and this long after a dry ending from L40 (home pays 0)
DRY_STAYS = 2               # stays in a row that never paid at all ...
DRY_STAYS_REST = 12 * 3600  # ... hold the next sailing this long (50 cp fare each)
MAINLAND_MAX_REST = 0       # ... and not at all when it ended still paying (20 min until 12-19)
MAINLAND_ANCHOR = "16928"   # Blackmoor's fountain: a stay keeps to rooms that walk back here
MAINLAND_FLEES = 3          # flees in one stay that end it (favor first)
PORTAL_GAP = 7200   # seconds between rides of a known portal (airship) to explore
FLEE_EXPECT = (r"You flee|attempt to flee|aren't fighting|cannot flee|too exhausted to flee"
               r"|unable to move|Not right now|thinking very clearly")
QUARANTINE_SLACK = 2    # recent death rooms (danger = level + 2) stay off-limits
# an avoid range whose note records a one-round hit ("249 hp in one round")
# stays shut until max hp is this many times that hit
ONE_ROUND_HIT = re.compile(r"(\d+)\+? hp (?:in |a |per )(?:one |a single )?(?:round|pass)", re.I)
HIT_MARGIN = 2.5
REOPEN_MARGIN = 2       # avoid_ranges stay shut this many levels past until_level
MAULED_SLACK = 6        # killed/mauled in seconds: shut for 6 levels (4 after a flee)
REFLEE_LEVELS = 3       # a flee counts as "fled again" if the room reopened this recently
_MOBN = r"([a-z][a-z-]*(?: [a-z-]+){0,3}?)"     # a mob's name: 4 words at most
HIT_BY_RE = re.compile(r"^(?:an?|the) " + _MOBN + r"'s \w+ [a-z]+ you\b"
                       r"|^(?:an?|the) " + _MOBN + r" [a-z]+ you[.!]$"
                       r"|^You (?:parry|dodge) (?:an?|the) " + _MOBN + r"'s attack", re.M)
FLEE_SLACK = 1          # rooms fled from an attacker: open again a level sooner than deaths
# a `list` line: "[Lv Price] Item" style, with the price either a bare number
# (copper) or coins ("3 gp").
SHOP_LINE = re.compile(r"^\s*\[\s*([^\]]*?)\s*\]\s+(.+?)\.?\s*$")
# ...or DoD's "31 A healing potion ......... [8 cp 3 sp]" (level, item, price)
DOD_SHOP_LINE = re.compile(r"^\s*(\d+)\s+(.+?)\s*\.{3,}\s*\[([^\]]+)\]\s*$")
# autoloot: "You get a war axe from the corpse of the goblin chieftan."
LOOT_RE = re.compile(r"^You get (.+?) from the corpse of (.+?)\.\s*$", re.M)
# a room line that is an object lying about, not scenery or the remains of a fight
FLOOR_ITEM = re.compile(r"\b(lies|lying|rests|resting|has been (left|dropped|discarded)|"
                        r"is here|are here|lie)\b", re.I)
NOT_ITEM = re.compile(r"corpse|blood|sliced-off|severed|torn-out|ripped|fountain|"
                      r"^You |tells you|says|smoke|fire burns|claws of|fangs of|beak of|"
                      r"is here,? (to|\w+ing)\b|commanding", re.I)


def to_copper(amount, unit):
    return int(str(amount).replace(",", "")) * COIN_VALUE[unit.lower()]


POTION_ITEM = re.compile(r"potion|vial|elixir", re.I)
# rooms not to sleep in (a sleeper sinks); "On The Shore" is dry
WET_ROOM = re.compile(r"^(An Underground Lake|.*Sanctuary Lake|A Long Water-filled Tunnel|"
                      r"A Water Filled Chamber)$|\bunder ?water\b", re.I)
POISONED_RE = re.compile(r"You feel very sick|You shiver and suffer")
FOOD_ITEM = re.compile(r"ration|bread|food|apple|pear|berry|berries|meat|biscuit|cake|pie|"
                       r"fish|herring|fruit|mushroom|cheese|jerky|sausage|steak|egg|loaf|"
                       r"roll|muffin|carrot|potato|nut|orange|banana|grape|melon|stew", re.I)
# whole words only, for food lying in a room: "A fisherman is here trying his
# luck." (#21004) passed for floor food, and on 11-27 the hungry bot walked back
# to him every 15 seconds ("get fish": "I see no fish here.")
FLOOR_FOOD = re.compile(r"\b(?:" + FOOD_ITEM.pattern + r")(?:e?s)?\b", re.I)
STOPWORDS = set("""a an the is are here there of and with in on at to from his her its
their this that some who which stands standing sits sitting lies lying wanders
wandering about around looks looking very small large big old young here.
is here fighting you you! it he she they your by for as up down into through
over under near""".split()) - {"young", "old", "small", "large", "big"}

log = logging.getLogger("dodbot")


def norm_dir(d):
    d = d.lower().strip()
    return ABBR.get(d, d)


def plural(n, word):
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def sig_of(name, desc, exits=()):
    # exits are part of identity: DoD reuses descriptions for grids of rooms
    text = (name.strip().lower() + "|" + re.sub(r"\s+", " ", desc).strip().lower()
            + "|" + ",".join(sorted(exits)))
    return hashlib.md5(text.encode()).hexdigest()[:12]


class Disconnected(Exception):
    pass


class Died(Exception):
    pass


# --------------------------------------------------------------------- telnet
class Conn:
    def __init__(self, host, port, raw_log):
        self.sock = socket.create_connection((host, port), timeout=20)
        self.sock.setblocking(False)
        self.buf = ""
        self.raw_log = raw_log
        self.last_send = 0.0

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _strip_telnet(self, data):
        out = bytearray()
        i = 0
        while i < len(data):
            b = data[i]
            if b == 255 and i + 1 < len(data):
                cmd = data[i + 1]
                if cmd in (251, 252, 253, 254):
                    i += 3
                elif cmd == 250:  # subnegotiation: skip to IAC SE
                    j = data.find(b"\xff\xf0", i)
                    i = len(data) if j < 0 else j + 2
                elif cmd == 255:
                    out.append(255)
                    i += 2
                else:
                    i += 2
                continue
            out.append(b)
            i += 1
        return out.decode("latin-1")

    def pump(self, timeout):
        """Read whatever is available within `timeout` seconds."""
        r, _, _ = select.select([self.sock], [], [], timeout)
        if not r:
            return ""
        try:
            data = self.sock.recv(65536)
        except BlockingIOError:
            return ""
        except OSError as e:
            raise Disconnected(str(e))
        if not data:
            raise Disconnected("server closed connection")
        text = self._strip_telnet(data)
        text = ANSI_RE.sub("", text).replace("\r", "")
        try:
            self.raw_log.write(text)
            self.raw_log.flush()
            if self.raw_log.tell() > SESSION_MAX:
                trim_log(self.raw_log)
        except OSError as e:
            # a full disk (other programs, 12-10 23:25) must not drop the link:
            # this OSError was taken for a connection error and we logged out
            if e.errno != errno.ENOSPC:
                raise
        if ECHO:
            sys.stdout.write(text)
            sys.stdout.flush()
        self.buf += text
        return text

    def send(self, line, secret=False):
        # Be polite to the server: at most ~4 commands per second.
        wait = 0.25 - (time.time() - self.last_send)
        # the same command over and over is a bot loop ("PUT A LID ON IT"):
        # slow right down so it can't flood the server
        self.repeats = self.repeats + 1 if line == getattr(self, "last_line", None) else 0
        self.last_line = line
        if self.repeats >= 10:
            wait = max(wait, 5.0)
            if self.repeats % 50 == 10:
                logging.getLogger("dodbot").warning("sent %r %d times running; throttling",
                                                    line, self.repeats)
        if wait > 0:
            time.sleep(wait)
        shown = "********" if secret else line
        self.raw_log.write(f"\n>>> {shown}\n")
        self.raw_log.flush()
        if ECHO:
            sys.stdout.write(f"\n>>> {shown}\n")
            sys.stdout.flush()
        try:
            self.sock.sendall(line.encode("latin-1") + b"\r\n")
        except OSError as e:
            raise Disconnected(str(e))
        self.last_send = time.time()

    def take(self):
        t, self.buf = self.buf, ""
        return t


# ------------------------------------------------------------------------ map
def cap_mult(times):
    """What a kill pays of its fresh worth once the kind has been killed `times`
    times (fight.c xp_compute; the fight's damage xp is cut the same way)."""
    if times >= 20:
        return 0.0
    m = (20 - times) / 20
    return m / 3 if times > 15 else m / 2 if times > 10 else m


def is_mob_line(mob, line):
    """Does this room line show this mob (a kill name like "a drow")? The line
    starts with the name, after any "(Translucent)"-style tags. The old test,
    the name's last words anywhere in the line, took "A small drow ..." for "a
    drow": on 12-05 the crystal-dagger grind attacked small drows (0 xp, 100-180
    hp a fight, six healer rests) and their count ended the stay at the kill cap."""
    low = re.sub(r"^(\([^)]*\)\s*)+", "", line.lower())
    m = mob.lower()
    if not m.startswith(("a ", "an ", "the ")):
        # no article ("locusts" dies from "A swarm of locusts ...", "sarit"):
        # the whole name as words anywhere in the line
        return re.search(r"\b" + re.escape(m) + r"\b", low) is not None
    return low.startswith(m) and (len(low) == len(m) or not low[len(m)].isalnum())


def kill_level(info, stats, brave=False):
    """Estimated level at which we kill this mob easily, or None if not known.
    `consider` rates a mob relative to the level we asked at (info["lvl"]);
    a rating of 1 or less was an easy fight then, and each point more needs
    another level. Every 3 wins take a level off (at most 2); a flee or death
    puts it above the level it happened at, unless we've beaten it 5 times
    for each bad fight (a death always counts)."""
    if not info or not info.get("kw") or info.get("con") is None or not info.get("lvl"):
        return None
    wins = stats.get("wins", 0)
    need = info["lvl"] + info["con"] - 1 - min(2, wins // 3)
    if not wins and info["con"] >= 0:
        # never beaten and not rated weaker: the estimate is optimistic at the
        # edge (a hermit, a slime creature and a snake each cost a ~22k flee the
        # hour they first came into range)
        need += 1
    if brave:
        # config brave_areas ("relax Mistwood", Gangien 11-14): at L23 every mob
        # within the old rule paid 0 xp. There a mob stays prey while its wins
        # at least match its flees and deaths, and an old death doesn't lock it
        bad = stats.get("flees", 0) + stats.get("deaths", 0)
        if bad and wins < bad:
            need = max(need, stats.get("level", 0) + bad)
        return need
    bad = stats.get("flees", 0) + 2 * stats.get("deaths", 0)
    # a flee costs ~22k xp at L16 while a mischievous rat pays 20-40k: two
    # wins per bad fight is still well ahead (5 locked out a 4-win, 1-flee rat)
    if bad and wins < 2 * bad:
        need = max(need, stats.get("level", 0) + bad)
    # stats["level"] is the level of the last fight, so one death barred a mob
    # for good, however weak: a newbie student (con -5, 17 wins) and an untamed
    # horse (con -5, 7 wins), blamed for room-prog deaths, were the two kinds
    # that would have kept the boar cycling off the kill list on 12-05. A mob
    # rated far weaker (con -4 or less) and beaten 5 times a death is cleared
    if stats.get("deaths") and not (info["con"] <= -4 and wins >= 5 * stats["deaths"]):
        need = max(need, stats.get("level", 0) + 2)
    return need


class WorldMap:
    def __init__(self, path):
        self.path = path
        self.rooms = {}      # vnum (as a string) -> room dict
        if os.path.exists(path):
            with open(path) as f:
                self.rooms = json.load(f)["rooms"]

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"rooms": self.rooms}, f, indent=1)
        os.replace(tmp, self.path)

    def add(self, info, rid):
        rid = str(rid)
        self.rooms[rid] = {
            "id": rid, "name": info["name"], "desc": info["desc"], "sig": info["sig"],
            "exits": {d: None for d in info["exits"]},  # dir -> room id | None | "X"
            "assumed": [],          # exits whose target was inferred, not walked
            "blocked": {},          # dir -> {"why": str, "level": int}
            "things": info["things"],
            "danger_level": 0,      # avoid while our level <= this
            "safe": False,          # no fighting allowed here
            "visits": 0,
            "first_seen": time.time(),
        }
        return rid

    def area_ranges(self):
        """area name -> [lowest vnum, highest vnum, rooms seen]"""
        out = {}
        for rid, r in self.rooms.items():
            a = r.get("area")
            if a:
                lo, hi, n = out.get(a, [int(rid), int(rid), 0])
                out[a] = [min(lo, int(rid)), max(hi, int(rid)), n + 1]
        return out

    def guess_area(self, rid):
        """Area whose known vnum range already spans this vnum (SMAUG areas own
        contiguous vnum blocks), if exactly one does."""
        v = int(rid)
        hits = [a for a, (lo, hi, _) in self.area_ranges().items() if lo <= v <= hi]
        return hits[0] if len(hits) == 1 else None

    def update_seen(self, rid, info, frozen=False):
        r = self.rooms[rid]
        r["visits"] += 1
        r["seen_at"] = time.time()
        if frozen:
            # hallucinating: the view may be of some other room. Its contents
            # still count when the name matches: frozen at mental state 100,
            # the town hunt chased bards and beggars long gone ("They aren't here")
            if info.get("name") == r.get("name"):
                r["things"] = info["things"]
            return
        # a view of some other room: Breaker the Bouncer throws you out of the
        # Blackmoor stone building (west of #16835) down to Hilorex's #1716, and the
        # prompt already says #1716 under the building's description. Stored, that
        # view erased Hilorex, "no food known" followed, and a scroll of return was
        # spent beside his fountain twice (11-17). Room names don't change
        if info.get("name") and r.get("name") and info["name"] != r["name"]:
            log.info("view of %r doesn't match #%s (%s); not stored", info["name"], rid, r["name"])
            return
        r["things"] = info["things"]
        for d in info["exits"]:
            r["exits"].setdefault(d, None)

    def frontier(self, rid, level):
        r = self.rooms[rid]
        out = []
        for d, tgt in r["exits"].items():
            if tgt is None:
                b = r["blocked"].get(d)
                if b and level < b["level"] + 5:
                    continue
                out.append(d)
        # a bribe link whose far side isn't mapped yet: crossing it explores
        out += [c for c, t in self.links.get(rid, {}).items()
                if t not in self.rooms and not r["blocked"].get(c)]
        return out

    level_now = 0   # our real level; set by the bot each tick
    links = {}      # config bribe_links: {room: {command: destination room}}
    fence = None    # a set of room ids: paths may not leave it (mainland stays)

    def passable(self, rid, level, allow=None, escape=False):
        r = self.rooms[rid]
        if rid == allow or escape:
            return True     # escape: already inside a closed range, walking out
        # config avoid_ranges are hard limits: no slack (braving, survival trips)
        # takes us through them before that level
        if r.get("avoid_until", 0) >= max(self.level_now, 1):
            return False
        return r["danger_level"] < level

    def path_to(self, start, goal_fn, level, allow=None, max_nodes=50000, loose=False,
                drops=False, escape=False):
        """BFS over known edges. Returns list of (dir, room_id) steps to the first
        room satisfying goal_fn, or None. loose=True also guesses that an exit
        can be walked backwards (A -east-> B, so B -west-> A), for when merged
        look-alike rooms have cut the map apart; walking it re-checks the map."""
        if start not in self.rooms:
            return None     # we don't know where we are (e.g. a look didn't parse)
        if goal_fn(start):
            return []
        # the fence only holds walks that start inside it: at 08:05 on 11-28 a
        # scroll took it home mid-step, the stay's fence still hid Hilorex's
        # food, and it read two more scrolls and prayed (favor 2500 -> 2287)
        fence = self.fence if self.fence is not None and start in self.fence else None
        back = {}
        if loose:
            for rid, r in self.rooms.items():
                for d, tgt in r["exits"].items():
                    if tgt in self.rooms and REV.get(d) in self.rooms[tgt]["exits"]:
                        back.setdefault(tgt, {}).setdefault(REV[d], rid)
        prev = {start: None}
        q = deque([start])
        while q and len(prev) < max_nodes:
            cur = q.popleft()
            edges = list(self.rooms[cur]["exits"].items())
            r = self.rooms[cur]
            edges += [(d, t) for d, t in back.get(cur, {}).items()
                      if r["exits"].get(d, None) is None
                      or (d in r["assumed"] and r["exits"][d] != "X")]  # "X": a wall
            # config bribe_links: a command that carries us off (Tredric on
            # Blackmoor Pier ships you to Elaevyan for 1 cp; Bareb ships you back)
            edges += list(self.links.get(cur, {}).items())
            blocked = self.rooms[cur]["blocked"]
            for d, nxt in edges:
                if not nxt or nxt == "X" or nxt in prev or nxt not in self.rooms:
                    continue
                b = blocked.get(d)
                # locked/refused; retry after a few levels. Our real level, not the
                # search level: braving past quarantine shouldn't open locked doors
                if b and min(level, self.level_now or level) < b["level"] + 5 \
                        and not (drops and b["why"] == "drop: one-way fall"):
                    continue
                if not self.passable(nxt, level, allow, escape):
                    continue
                if fence is not None and nxt not in fence and not escape:
                    continue
                if all(t == "X" for t in self.rooms[nxt]["exits"].values()):
                    continue    # "Exits: none" and searching found nothing: only recall gets us out
                prev[nxt] = (cur, d)
                if goal_fn(nxt):
                    steps = []
                    node = nxt
                    while prev[node] is not None:
                        p, dd = prev[node]
                        steps.append((dd, node))
                        node = p
                    return list(reversed(steps))
                q.append(nxt)
        return None


def trim_log(f):
    """Cut an append-mode log file down to its last SESSION_KEEP bytes, from a line start."""
    with open(f.name, "rb") as r:
        r.seek(-SESSION_KEEP, os.SEEK_END)
        tail = r.read()
    tail = tail[tail.find(b"\n") + 1:]
    f.truncate(0)
    f.buffer.write(tail)
    f.flush()


# ------------------------------------------------------------------------ bot
class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        # config "wants": [[label, pattern, how many], ...] kept on hand like
        # WANTS (12-25: potions of healing and scrolls of detect invisibility
        # for the ninja leader round)
        for lab, pat, n in cfg.get("wants", []):
            if not any(w[0] == lab for w in WANTS):
                WANTS.append((lab, pat, int(n)))
        # spec_guard mobs (special.c): they join any fight in their room against
        # a fighter with alignment under 300, and ours is -1000. Room lines from
        # ~/dod_src area files (guards.json); names learned from their yell too
        try:
            with open(os.path.join(HERE, "guards.json")) as f:
                self.guard_lines = [g for g in json.load(f) if len(g) > 8]
        except (OSError, ValueError):
            self.guard_lines = []
        # rooms where an aggressive SENTINEL mob is reset (mud.h act bits 2|32),
        # from ~/dod_src area files (lairs.json): room -> its room lines
        try:
            with open(os.path.join(HERE, "lairs.json")) as f:
                self.lairs = json.load(f)
        except (OSError, ValueError):
            self.lairs = {}
        os.makedirs(LOG_DIR, exist_ok=True)
        self.raw_log = open(os.path.join(LOG_DIR, "session.log"), "a", encoding="utf-8")
        self.map = WorldMap(MAP_FILE)
        self.map.links = {}
        for l in self.cfg.get("bribe_links", []):
            self.map.links.setdefault(str(l["room"]), {})[l["cmd"]] = str(l["to"])
        for r in self.map.rooms.values():
            for d in [d for d, b in r.get("blocked", {}).items()
                      if "can't see a thing" in str(b)]:
                del r["blocked"][d]
        self.state = self._load_state()
        # apply_avoid only raises avoid_until, so lowering a range's until_level
        # in config never took effect: the Sands (until 44 -> 43 on 12-10) kept
        # avoid_until 46 and stayed impassable at L46. Recompute it for rooms in
        # a range (one-round holds are set again by hold_one_round_killers)
        ranges = self.cfg.get("avoid_ranges", []) + self.state.get("auto_avoid", [])
        for rid, r in self.map.rooms.items():
            if rid.isdigit() and any(a["from"] <= int(rid) <= a["to"] for a in ranges):
                r.pop("avoid_until", None)
            # the same for closed_exits taken out of config: apply_avoid only
            # adds the block (#6101 west, reopened for the camp on 12-18)
            keep = self.cfg.get("closed_exits", {}).get(rid, [])
            for d in [d for d, b in r.get("blocked", {}).items()
                      if isinstance(b, dict) and b.get("why") == "config closed_exits"
                      and d not in keep]:
                del r["blocked"][d]
        for rid in self.map.rooms:
            self.apply_avoid(rid)
        self.conn = None
        self.room = None            # current room id
        self.hp = self.maxhp = self.mv = self.maxmv = 1
        self.silent = {}    # (room, dir) -> moves that got no answer at all
        self.refusals = {}  # (room, dir) -> "cannot go that way" for a walked exit
        self.fighting = False
        self.stop_asked = 0
        self.level = self.state.get("level", 1)
        self.pracs = 0
        self.hungry = self.thirsty = False
        self.parched = False        # DYING of THIRST: the game won't let us sleep
        self.starving = False       # STARVING: same
        self.leveled = True         # practice check on startup
        self.players = set()
        self.last_who = 0
        self.last_save = time.time()
        self.last_score = 0
        self.quaffing = False
        self.started = time.time()
        self.tnl = None
        self.weapon = None
        self.worn = None
        self.owner = cfg.get("owner", "Gangien").lower()
        self.tell_queue = deque()   # (name, message) waiting for a reply
        self._tell_buf = ""
        self.last_reply = {}        # name -> [reply timestamps]

    # ---------------------------------------------------------------- state
    def _load_state(self):
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE) as f:
                return json.load(f)
        return {"kills": 0, "deaths": 0, "xp_gained": 0, "level": 1,
                "mob_lines": {},     # room line -> {"kw": str|"", ...}
                "mob_stats": {},     # room line -> {"wins","flees","deaths","level"}
                "corpse_room": None, "consider_unknown": []}

    def save(self):
        self.state["level"] = self.level
        self.state["rooms_mapped"] = len(self.map.rooms)
        self.state["areas"] = {a: {"vnums": f"{lo}-{hi}", "rooms": n}
                               for a, (lo, hi, n) in sorted(self.map.area_ranges().items())}
        self.state["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        tmp = STATE_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.state, f, indent=1)
            os.replace(tmp, STATE_FILE)
            self.map.save()
        except OSError as e:
            # a full disk (17:55 and 20:06 on 12-10, from other programs) raised
            # out of the loop and dropped the link: ~10 s link-dead, which in a
            # fight overseas is a free beating. Keep playing; the last good
            # files stay (writes are tmp + replace) and the next save retries
            log.warning("save skipped: %s", e)
            for t in (tmp, self.map.path + ".tmp"):
                try:
                    os.remove(t)
                except OSError:
                    pass
            self.last_save = time.time()     # the next try comes in a minute
            return
        self.last_save = time.time()

    # ---------------------------------------------------------------- io
    def _scan_events(self, text):
        """Update flags from any text the server sends, wherever it appears."""
        self._scan_tells(text)
        if "is DEAD!!" in text:
            self.last_dead_at = time.time()
            if "You have been KILLED" not in text:
                # a chunk can start mid-line: put the last chunk's unfinished
                # line in front so the name is whole
                tail = getattr(self, "scan_tail", "")
                tail = "" if "DEAD!!" in tail else tail     # counted already
                for m in re.finditer(r"^(?:<[^>]*>\s*)*(.+?) is DEAD!!", tail + text, re.M):
                    self.track_kill(m.group(1))
                    self.dead_kind = m.group(1).strip().lower()     # for fight_paid
        self.scan_tail = text.rsplit("\n", 1)[-1][-200:] if "\n" in text \
            else (getattr(self, "scan_tail", "") + text)[-200:]
        m = FLED_RE.search(text)
        if m:
            # the foe ran off wounded: where to, for pursue()
            self.foe_fled = (time.time(), m.group(1), m.group(2))
        # stunned mid-fight ("smashes into you, leaving you stunned!"): the prompt
        # drops the foe's condition until we come to, and fight_loop took that for
        # a win. At #3141 on 11-24 a drunken orcish smith went on hitting while it
        # lay down to rest at 53 hp; it woke at 9, fled and prayed out
        if STUN_RE.search(text):
            self.stunned_at = time.time()
        if LIGHT_OUT_RE.search(text):
            self.light_out = True
        if "incompatible with the ideals of your race" in text:
            self.state["race_trouble"] = time.time()
        if HALLUC_RE.search(text):
            if not self.hallucinating():
                log.warning("hallucinating: not storing room views for 10 minutes")
            self.halluc_until = time.time() + 600
        for m in PROMPT_RE.finditer(text):
            prev_hp, was_fighting = self.hp, self.fighting
            if self.fighting:
                # the worst single round (prompt to prompt): fight_loop's own reads
                # can span two rounds, which doubled it and had it fleeing (45k xp)
                # a wild tabby with 145/320 hp left on 11-09
                self.round_worst = max(getattr(self, "round_worst", 0),
                                       (self.hp or 0) - int(m.group(1)))
            self.hp, self.maxhp = int(m.group(1)), max(1, int(m.group(2)))
            self.mv, self.maxmv = int(m.group(3)), max(1, int(m.group(4)))
            if prev_hp and not was_fighting and prev_hp - self.hp > 0.3 * self.maxhp:
                # hurt badly with no fight on: the room itself (12-04: #5527's
                # rand_prog "c necro $r", 552 -> 32 hp, then it slept there and died)
                self.hurt_room = (self.room, time.time())
            tail = m.group(5).strip()
            self.fighting = not re.fullmatch(r"-?\d+tnl", tail) or (
                was_fighting and time.time() - getattr(self, "stunned_at", 0) < STUN_HOLD)
            if re.fullmatch(r"-?\d+tnl", tail):
                new_tnl = int(tail[:-3])
                if was_fighting and not self.fighting:
                    ft = self.__dict__.pop("fight_tnl", None)
                    if ft:
                        self.fight_paid(ft, new_tnl)
                self.tnl = new_tnl
            elif self.fighting:
                self.foe_cond = tail    # "nasty wounds", "almost dead", ...
                if not was_fighting:
                    # hp as the fight began: mauled() measures the opening rounds
                    self.combat_began = (time.time(), prev_hp or self.hp)
                    self.disarm_tried = False
                    self.fight_tnl = (self.tnl, self.level,
                                      (self.map.rooms.get(self.room) or {}).get("area"), self.room)
        if "coins: you can't carry that many" in text:
            self.coins_left = True
        if HUNGRY_RE.search(text):
            self.hungry = True
        if STARVING_RE.search(text):
            self.starving = True    # this also wakes us from sleep
        if THIRSTY_RE.search(text):
            self.thirsty = True
        if "quaff" in text or "stomach" in text or "thirst quenching" in text:
            self.stomach_scan(text)
        if PARCHED_RE.search(text):
            self.parched = True     # this also wakes us from sleep
        if POISONED_RE.search(text):
            self.poisoned_at = time.time()
        if "flash of lightning you just saw flows through your body" in text:
            self.lightning_at = time.time()
        # config flee_mobs: hunters we can't beat. The Sands' lamia (L45, ~3,100
        # hp, parries and dodges nearly every blow) follows every flee ("Alas, we
        # meet again"): 6 flees in 22 s on 12-11 05:04, 264 -> 101 hp, ~1M xp
        fm = getattr(self, "flee_mob_re", None)
        if fm is None:
            names = [re.escape(n) for n in self.cfg.get("flee_mobs", [])]
            fm = self.flee_mob_re = re.compile(
                r"(?:\b(?:%s)\b[^\n]*\byou\b|\byou[^\n]*\b(?:%s)\b)" % (("|".join(names),) * 2),
                re.I) if names else False
        if fm and fm.search(text):
            self.hunter_at = time.time()
        # who is hitting us, by name: the crowd rule below looked only at the
        # room as the fight began. At 21:43 on 12-16 a greater hatori joined a
        # troll fight, it fought on to 295/852 and fled twice (~355k)
        hb = self.__dict__.setdefault("hit_by", {})
        for m in HIT_BY_RE.finditer(text):
            hb[(m.group(1) or m.group(2) or m.group(3)).lower()] = time.time()
        for m in re.finditer(r"^(?:an?|the) (.+?) is DEAD!!", text, re.M | re.I):
            hb.pop(m.group(1).lower(), None)
        # the room form only: "X is a KILLER! PROTECT THE INNOCENT" is a shout
        # heard game-wide when a guard catches a player killer
        if "screams 'PROTECT THE INNOCENT" in text:
            self.guard_joined = time.time()
            gm = re.search(r"([A-Za-z][\w ,'-]*?) screams 'PROTECT THE INNOCENT", text)
            if gm:
                gname = re.sub(r"^(the|a|an) ", "", gm.group(1).strip().lower())
                names = self.state.setdefault("guard_names", [])
                if gname and gname not in names and len(gname) > 3:
                    names.append(gname)
                    log.info("guard learned: %s", gname)
        if "You feel less sick" in text:
            self.poisoned_at = 0
        if HEAL_MSG.search(text) and self.room and not self.quaffing:
            r = self.map.rooms.get(self.room)
            if r is not None and not r.get("healer"):
                r["healer"] = True
                log.info("healer room found: #%s %s", self.room, r["name"])
        for m in FARE_RE.finditer(text):
            npc, dest, amount, unit = m.groups()
            unit = unit.lower()
            if unit in COIN_VALUE:
                fares = self.state.setdefault("fares", {})
                if dest not in fares:
                    log.info("fare: %s charges %s %s for passage to %s", npc, amount, unit, dest)
                fares[dest] = {"copper": to_copper(amount, unit), "price": f"{amount} {unit}",
                               "room": self.room, "npc": npc.lower(),
                               "taken": fares.get(dest, {}).get("taken", False)}
        for m in LOOT_RE.finditer(text):
            self.note_loot(m.group(1), m.group(2))
        if "DISARMS you" in text:
            self.disarmed = True
        # buff wear-offs: warcry() renews them before the next fight
        if "Your muscles have cooled down" in text:
            self.warmup_next = 0
            self.warm_off = True        # known to be off: a cramp now is a real failure
            self.state.pop("warm_max", None)
        if "You begin to calm down" in text:
            self.frenzy_next = 0
        if "You raise a level" in text:
            self.level += 1
            self.leveled = True
            self.title_sent = None  # levelling resets the title to the class title
            log.info("LEVEL UP -> %d", self.level)
        for m in re.finditer(r"obtained experience level (\d+)", text):
            self.level = int(m.group(1))
            self.leveled = True
            self.title_sent = None  # levelling resets the title to the class title
            log.info("LEVEL UP -> %d", self.level)
        for m in re.finditer(r"You receive (\d+) experience points", text):
            self.state["xp_gained"] += int(m.group(1))
            self.last_xp = int(m.group(1))
        if "is DEAD!!" in text and "You have been KILLED" not in text:
            m = re.search(r"^(?:<[^>]*>\s*)*(.+?) is DEAD!!", text, re.M)
            if m:
                self.last_dead_name = m.group(1).strip().lower()
            self.state["kills"] += text.count("is DEAD!!")
            self.note_kills(text.count("is DEAD!!"))
        if "(C)ontinue" in text or "[Hit Return" in text or "Press [ENTER]" in text \
                or "[Press Return" in text:
            self.conn.send("")
        if "You have been KILLED" in text or "Everything begins to fade to black" in text \
                or "Your soul pulls free of its mortal body" in text:
            # the room we die in, before raising: read() sets death_vnum only
            # after this returns, so the raise skipped it and deaths went down
            # as #None (a cave fisher in #1051 at 16:20 on 11-24)
            cut = [j for j in (text.find("You have been KILLED"),
                               text.find("Everything begins to fade"),
                               text.find("Your soul pulls free")) if j >= 0]
            vn = re.findall(r"<#(-?\d+)>", text[:min(cut)])
            self.death_vnum = vn[-1] if vn else getattr(self, "last_vnum", None)
            raise Died()

    def _scan_tells(self, text):
        # tells can be split across reads, so only look at complete lines
        self._tell_buf += text
        *lines, self._tell_buf = self._tell_buf.split("\n")
        for line in lines:
            m = TELL_RE.match(PROMPT_RE.sub("", line).strip())
            if m and m.group(1).lower() != self.cfg["name"].lower():
                log.info("TELL from %s: %s", m.group(1), m.group(2))
                self.tell_queue.append((m.group(1), m.group(2).strip()))

    def handle_tells(self):
        """Answer queued tells from players: !commands, or the command list."""
        while self.tell_queue:
            name, msg = self.tell_queue.popleft()
            is_owner = name.lower() == self.owner
            if not is_owner and name.lower() not in self.players:
                self.refresh_who()
                if name.lower() not in self.players:
                    continue  # an NPC (Gurg, Hilorex...) or not a visible player
            now = time.time()
            recent = [t for t in self.last_reply.get(name, []) if now - t < 60]
            if len(recent) >= 6:
                continue  # don't get into a tell loop with another bot
            self.last_reply[name] = recent + [now]
            cmd = msg[1:].split()[0].lower() if msg.startswith("!") and len(msg) > 1 else ""
            if cmd == "quote":
                q, who = random.choice(QUOTES)
                replies = [f'"{q}" -- {who}']
            elif cmd == "summary":
                replies = self.summary()
            elif cmd == "cmd" and is_owner:
                replies = self.owner_command(msg[len("!cmd"):].strip())
            else:
                cmds = ", ".join(f"!{c} ({d})" for c, d in TELL_COMMANDS.items()
                                 if c not in OWNER_COMMANDS or is_owner)
                replies = [f"Hi, I'm Cartobot, an exploring bot. Commands: {cmds}"]
                if self.cfg.get("web_url"):
                    replies.append(f"Maps and stats: {self.cfg['web_url']}")
            for reply in replies:
                self.cmd(f"tell {name} {reply}")

    def owner_command(self, line):
        """!cmd from the owner: run it and report back what the game said."""
        if not line:
            return ["Usage: !cmd <mud command>, e.g. !cmd score"]
        log.info("owner command from %s: %s", self.owner, line)
        t = self.cmd(line, timeout=5)
        if "Exits:" in t:
            self.room = None  # it moved us; relocate on the next step
        out = [l.strip() for l in PROMPT_RE.sub("", t).split("\n") if l.strip()]
        if not out:
            return [f"Did '{line}' (no output)."]
        text = " | ".join(out)
        if len(text) > 300:
            text = text[:297] + "..."
        return [f"Did '{line}': {text}"]

    def summary(self):
        """A few tells' worth of stats for !summary."""
        st, rooms = self.state, self.map.rooms
        skills = sorted(((v, k) for k, v in st.get("skills", {}).items()
                         if v > 0 and k != "common"), reverse=True)[:3]
        power = (f"Power: level {self.level}, {self.hp}/{self.maxhp} hp, "
                 + (f"{self.tnl} xp to next level, " if self.tnl is not None else "")
                 + f"{plural(st['kills'], 'kill')}, {plural(st['deaths'], 'death')}"
                 + (f", wielding {self.weapon}" if self.weapon else "")
                 + (f", {plural(self.worn, 'item')} worn" if self.worn else "")
                 + (", best skills: " + ", ".join(f"{k} {v}%" for v, k in skills)
                    if skills else "") + ".")
        frontier = sum(len(self.map.frontier(rid, self.level)) for rid in rooms)
        names = len({r["name"] for r in rooms.values()})
        healers = sum(1 for rid in rooms if self.is_healer_room(rid))
        danger = sum(1 for r in rooms.values() if r["danger_level"] >= self.level)
        here = rooms[self.room]["name"] if self.room in rooms else "somewhere unknown"
        area = rooms.get(self.room, {}).get("area")
        if area:
            here += f" ({area})"
        explore = (f"Exploration: {plural(len(rooms), 'room')} mapped ({names} distinct names) "
                   f"in {plural(len(self.map.area_ranges()), 'area')}, "
                   f"{plural(frontier, 'unexplored exit')} left, {plural(healers, 'healer room')} known, "
                   f"{plural(danger, 'room')} too dangerous for now. Currently in {here}.")
        up = int(time.time() - self.started)
        coins = self.coins()    # fresh from `worth`; the saved total can be stale
        copper = st.get("copper")
        carried = " ".join(f"{coins[u]:,} {u}" for u in ("pp", "gp", "ep", "sp", "cp")
                           if coins.get(u)) or "no coins"
        if len([u for u in coins if coins[u]]) > 1:
            carried += f" ({copper:,} cp in all)"
        fares = st.get("fares", {})
        prey = max(st.get("mob_stats", {}).items(), key=lambda kv: kv[1].get("wins", 0),
                   default=None)
        other = (f"Other: up {up // 3600}h{up % 3600 // 60:02d}m this session, "
                 + f"carrying {carried}, "
                 + "".join(f"passage to {d} costs {f['price']}"
                           f"{' (can afford)' if copper and copper >= f['copper'] else ''}, "
                           for d, f in fares.items())
                 + f"{st.get('xp_gained', 0):,} xp earned in total"
                 + (f", favorite prey: {prey[0].rstrip('.')} ({plural(prey[1].get('wins', 0), 'win')})"
                    if prey and prey[1].get("wins") else "")
                 + "".join(f", no xp in {a} until {50 - n} more kills elsewhere"
                           for a, n in st.get("worn_areas", {}).items())
                 + (", currently hungry" if self.hungry else "")
                 + (", currently thirsty" if self.thirsty else "") + ".")
        return [power, explore, other]

    def read(self, timeout=3.0, expect=None, need_prompt=True):
        """Collect server output until a prompt arrives (and `expect` matches,
        if given) or timeout. Returns the collected text."""
        end = time.time() + timeout
        got = ""
        while time.time() < end:
            chunk = self.conn.pump(min(0.5, max(0.01, end - time.time())))
            if chunk:
                got += chunk
                self._scan_events(chunk)
            prompt_ok = (not need_prompt) or PROMPT_RE.search(got)
            if prompt_ok and (expect is None or re.search(expect, got, re.M)):
                # drain a bit more in case more lines are in flight
                more = self.conn.pump(0.05)
                if more:
                    got += more
                    self._scan_events(more)
                break
        self.conn.take()
        # the room we die in: the last prompt before the death text (the next
        # one is the Magical Room). A cave fisher killed it one step after a
        # flee, before it had looked, and the death went down as #None
        i = got.find("Your soul pulls free")
        vn = re.findall(r"<#(-?\d+)>", got if i < 0 else got[:i])
        if vn:
            self.last_vnum = vn[-1]
        if i >= 0:
            self.death_vnum = getattr(self, "last_vnum", None)
        return got

    def cmd(self, line, timeout=4.0, expect=None):
        self.conn.take()
        self.conn.send(line)
        return self.read(timeout=timeout, expect=expect)

    # ---------------------------------------------------------------- login
    def connect(self):
        c = self.cfg
        log.info("connecting to %s:%s", c["host"], c["port"])
        self.conn = Conn(c["host"], c["port"], self.raw_log)
        got = ""
        end = time.time() + 30
        stage = "name"
        while time.time() < end:
            got += self.conn.pump(0.5)
            low = got.lower()
            if stage == "name" and "enter your character's name" in low:
                self.conn.send(c["name"])
                got, stage = "", "pass"
            elif stage == "pass" and "password" in low:
                self.conn.send(c["password"], secret=True)
                got, stage = "", "in"
            elif stage == "in":
                if "wrong password" in low:
                    raise SystemExit("wrong password in config.json")
                if "press [enter]" in low or "press return" in low or "[hit return" in low:
                    self.conn.send("")
                    got = ""
                if "reconnecting" in low or "fading from reality" in low \
                        or "exits:" in low or PROMPT_RE.search(got):
                    break
        self.conn.take()
        time.sleep(1)
        self.cmd("")
        self.cmd("prompt " + PROMPT)
        self.cmd("fprompt " + FPROMPT)
        self.cmd("wimpy 0")
        self.cmd("wake")
        self.cmd("stand")
        self.cmd("config +autoloot")
        self.cmd("config +autogold")
        self.devote()
        if not self.state.get("deities_listed"):
            # one-off: record the deity list (choosing a deity whose alignment
            # suits a Half-Troll, 11-14)
            t = PROMPT_RE.sub("", self.cmd("deities", timeout=6)).strip()
            log.info("DEITIES:\n%s", t)
            self.state["deities_listed"] = time.time()
        log.info("logged in")
        # set the recall point again at every login: after the server's 05:00
        # restart on 12-15 the scrolls landed at Hilorex again (a pfile older
        # than the `recall 2`), and each visit cost the 50 cp fare once more
        self.state.pop("recall_point_set", None)
        self.just_logged_in = True     # update_fence: was the last gap an outage?
        self.refresh_score()
        self.localize()

    # ---------------------------------------------------------------- parsing
    def parse_room(self, text):
        """Find a room block (name / desc / Exits: / contents) in text."""
        segs, pos = [], 0
        for pm in PROMPT_RE.finditer(text):
            vm = VNUM_RE.match(pm.group(0))
            segs.append((text[pos:pm.start()], vm.group(1) if vm else None))
            pos = pm.end()
        segs.append((text[pos:], None))
        for seg, vnum in segs:
            # a floorless room shows itself, then the room we land in
            seg = seg.rsplit("You're falling down...", 1)[-1]
            lines = [l.rstrip() for l in seg.split("\n")]
            ex = next((i for i, l in enumerate(lines) if l.startswith("Exits:")), None)
            if ex is None:
                continue
            body = [l for l in lines[:ex]]
            while body and not body[0].strip():
                body.pop(0)
            if not body:
                continue
            # room name: first short line not ending in sentence punctuation
            ni = 0
            for i, l in enumerate(body):
                s = l.strip()
                if s and len(s) < 70 and not s.endswith((".", "!", "?", '"', "'")):
                    ni = i
                    break
            name = body[ni].strip()
            desc = "\n".join(body[ni + 1:]).strip()
            exits_txt = lines[ex][len("Exits:"):].strip().lower()
            exits = []
            if exits_txt not in ("none", "none."):
                for tok in exits_txt.split():
                    d = norm_dir(re.sub(r"[^a-z]", "", tok))
                    if d in DIRS:
                        exits.append(d)
            things = [l.strip() for l in lines[ex + 1:] if l.strip()]
            return {"name": name, "desc": desc, "exits": exits, "things": things,
                    "sig": sig_of(name, desc, exits), "vnum": vnum}
        # no light: nothing shown but the vnum in the prompt
        for seg, vnum in segs:
            if "It is pitch black" in seg and vnum is not None:
                return {"name": "(dark room)", "desc": "", "exits": [], "things": [],
                        "sig": "", "vnum": vnum, "dark": True}
        return None

    def refresh_score(self):
        t = self.cmd("score", expect=r"Level\s*:")
        m = re.search(r"Level\s*:\s*(\d+)", t)
        if m:
            self.level = int(m.group(1))
        m = re.search(r"Total Copper\s*:\s*([\d,]+)", t)
        if m:
            self.state["copper"] = int(m.group(1).replace(",", ""))
        self.hungry = bool(re.search(r"You are (hungry|starving|famished|ravenous)", t))
        self.starving = self.hungry and bool(re.search(r"You are starving", t, re.I))
        self.thirsty = bool(re.search(r"You are (thirsty|parched|in danger of dehydrating"
                                      r"|dying of thirst)", t, re.I))
        self.parched = self.thirsty and bool(re.search(r"dehydrating|dying of thirst", t, re.I))
        m = re.search(r"Alignment\s*:\s*\S*?\[?(-?\d+)\]?", t)
        if m:
            self.state["alignment"] = int(m.group(1))
        norm = t.replace("You're", "You are")
        ms = next((v for line, v in MENTAL_LINES if line in norm), None)
        if ms is not None:
            if ms != getattr(self, "mental", None):
                log.info("mental state: %s (~%d)",
                         next(line for line, v in MENTAL_LINES if line in norm), ms)
            self.mental = ms
        self.last_score = time.time()

    def refresh_who(self):
        t = self.cmd("who", timeout=4)
        names = set()
        for m in re.finditer(r"\]\s+(?:\(\w+\)\s+)*([A-Z][a-z]+)", t):
            names.add(m.group(1).lower())
        names.discard(self.cfg["name"].lower())
        if names:
            self.players = names
        self.last_who = time.time()

    # ---------------------------------------------------------------- mapping
    def apply_avoid(self, rid):
        """Treat vnum ranges listed in config avoid_ranges as quarantined until
        until_level: places with aggressive killers (Scotia's paladin school)."""
        if not rid.isdigit():
            return
        # config closed_exits {room: [dirs]}: exits never taken. Willowland's
        # whitelist (route and loop, from willow.are) shuts every exit leaving it,
        # so exploring there can't step into the castles or the death traps
        for d in self.cfg.get("closed_exits", {}).get(rid, []):
            self.map.rooms[rid]["blocked"][d] = {"why": "config closed_exits", "level": 10 ** 6}
        for a in self.cfg.get("avoid_ranges", []) + self.state.get("auto_avoid", []):
            if a["from"] <= int(rid) <= a["to"]:
                # REOPEN_MARGIN: a level adds only ~6 hp, so a range reopened on
                # the level its until_level ran out. At 21:19 on 11-28, minutes
                # after L33, Vanisias Vengeance (shut through L32) killed it from
                # 434 hp on landing (death 67, favor 2500 -> 2102); Draywin and
                # Tamwich camp had reopened on that level-up too
                until = a["until_level"] + REOPEN_MARGIN
                r = self.map.rooms[rid]
                hits = [int(x) for x in ONE_ROUND_HIT.findall(a.get("why", ""))]
                if hits:
                    r["avoid_hit"] = max(r.get("avoid_hit", 0), max(hits))
                r["danger_level"] = max(r["danger_level"], until)
                r["avoid_until"] = max(r.get("avoid_until", 0), until)

    def localize(self, prev=None, prev_dir=None, text=None):
        """Work out which mapped room we are in, adding it if new."""
        info = self.parse_room(text) if text else None
        if info is None:
            t = self.cmd("look", expect=r"^Exits:|pitch black")
            if "In your dreams" in t or "You can't see anything, you're sleeping" in t:
                self.cmd("wake")
                self.cmd("stand")
                t = self.cmd("look", expect=r"^Exits:|pitch black")
            info = self.parse_room(t)
        if info is None:
            if "can't see a thing" in (t if not text else text):
                # blinded (forsaking Tecklai for Aer'isalia brought "a terrible
                # curse", 11-14): it looked every 4 seconds. Rest until it lifts
                if time.time() >= getattr(self, "blind_until", 0):
                    log.warning("blind: resting until it lifts")
                if time.time() - getattr(self, "blind_aff_at", 0) > 600:
                    self.blind_aff_at = time.time()
                    a = PROMPT_RE.sub("", self.cmd("affected", timeout=5)).strip()
                    log.info("blind; affected: %s", a.replace("\n", " / ")[:400])
                self.blind_until = time.time() + 60
                return None
            log.warning("could not parse room")
            return None
        if info["vnum"] is None:
            # room text arrived without its prompt: look again for the vnum
            info = self.parse_room(self.cmd("look", expect=r"^Exits:|pitch black"))
            if info is None or info["vnum"] is None:
                log.warning("no room vnum in prompt")
                self.room = None
                return None
        m = self.map
        rid = info["vnum"]
        if rid not in m.rooms:
            m.add(info, rid)
            log.info("NEW ROOM #%s %s  (%d mapped)", rid, info["name"], len(m.rooms))
            self.apply_avoid(rid)
            if info.get("dark"):
                # can't see the exits: feel our way out in every direction
                m.rooms[rid]["exits"] = {d: None for d in DIRS}
                m.rooms[rid]["dark"] = True
        if "area" not in m.rooms[rid] and m.guess_area(rid):
            m.rooms[rid]["area"] = m.guess_area(rid)
        if "area" not in m.rooms[rid]:
            w = self.cmd("where", expect=r"You are in area")
            am = re.search(r"You are in area (.+?)(?: \(By [^)]*\))?\.?\s*$", w, re.M)
            if am:
                m.rooms[rid]["area"] = am.group(1).strip()
        if info.get("dark"):
            m.rooms[rid]["visits"] += 1
            m.rooms[rid]["seen_at"] = time.time()
        else:
            if m.rooms[rid].get("dark"):
                # lit at last: keep only the real exits
                r = m.rooms[rid]
                r.update(name=info["name"], desc=info["desc"], dark=False)
                r["exits"] = {d: t for d, t in r["exits"].items()
                              if d in info["exits"] or t not in (None, "X")}
            m.update_seen(rid, info, frozen=self.hallucinating())
        if prev and prev_dir:
            pr = m.rooms[prev]
            old = pr["exits"].get(prev_dir)
            miss = getattr(self, "exit_misses", {})
            self.exit_misses = miss
            key = (prev, prev_dir)
            # misses count only while they land in the same room: replies lagging
            # a command behind showed #2200 east going to #2200, then to #1600
            # (really its north), and rewrote four Hobgoblin Keep exits, which
            # shut the bot in the keep for half an hour
            if old not in (None, "X", rid, prev) and prev_dir in pr["exits"]:
                n = miss[key][1] + 1 if miss.get(key, (None,))[0] == rid else 1
                miss[key] = (rid, n)
            else:
                miss.pop(key, None)
            if old not in (None, "X", rid, prev) and prev_dir not in pr["assumed"] \
                    and miss.get(key, (None, 0))[1] < 2:
                # a walked exit now goes elsewhere: we were moved (a transfer,
                # a summons), not the map; leave the exit alone. Twice running,
                # though, the exit itself has changed: Crow Marsh's (#21087
                # south) went to #21084 98 times while the map said #21088
                log.info("moved to #%s while going %s from #%s (not #%s); exit kept",
                         rid, prev_dir, prev, old)
                self.room = rid
                self.room_info = info
                return rid
            if old not in (None, rid):
                log.info("exit %s from #%s changed -> #%s", prev_dir, prev, rid)
            pr["exits"][prev_dir] = rid
            if prev_dir in pr["assumed"]:
                pr["assumed"].remove(prev_dir)
            back = REV[prev_dir]
            r = m.rooms[rid]
            if back in r["exits"] and r["exits"][back] is None:
                r["exits"][back] = prev
                r["assumed"].append(back)
        self.room = rid
        self.room_info = info
        return rid

    # ---------------------------------------------------------------- movement
    def move(self, d, expect_room=None):
        """Move one step. Returns True on success."""
        if d not in REV:
            return self.take_link(d, expect_room)
        prev = self.room
        for attempt in range(3):
            t = self.cmd(d, timeout=5, expect=MOVE_RESULT)
            low = t.lower()
            if "Exits:" in t or "pitch black" in t:
                if prev:
                    self.map.rooms[prev]["blocked"].pop(d, None)   # it worked after all
                self.localize(prev, d, t)
                if "falling down" in low and prev and self.room != prev \
                        and self.map.path_to(self.room, lambda x: x == prev, self.level) is None:
                    # dropped somewhere with no known way back: never take it again
                    self.map.rooms[prev]["blocked"][d] = {"why": "drop: one-way fall",
                                                          "level": 10 ** 6}
                    log.info("one-way drop: %s from #%s fell to #%s; blocked", d, prev, self.room)
                if "falling down" in low and self.room == prev and attempt < 2:
                    # fell straight back (e.g. a pit under a floorless room)
                    self.mark_pit(prev)
                    if self.take_flight():
                        continue
                here = self.map.rooms.get(self.room or "", {})
                if prev and self.room != prev and here.get("avoid_until", 0) >= self.level \
                        and d in REV and not getattr(self, "backing_out", False):
                    # an unexplored exit led into a closed vnum range (its vnum
                    # couldn't be known beforehand): step straight back out. At
                    # L19 it walked into the closed checkpoint #18072 and died
                    log.info("#%s is closed until L%d: backing out %s", self.room,
                             here["avoid_until"], REV[d])
                    self.map.rooms[prev]["blocked"][d] = {"why": "into a closed range",
                                                          "level": here["avoid_until"]}
                    self.backing_out = True
                    try:
                        self.move(REV[d])
                    finally:
                        self.backing_out = False
                    return False
                if expect_room and self.room != expect_room:
                    log.info("expected #%s but in #%s", expect_room, self.room)
                    return False
                return True
            if "is closed" in low:
                o = self.cmd(f"open {d}")
                if "locked" in o.lower():
                    # works if we carry its key
                    u = self.cmd(f"unlock {d}")
                    log.info("unlock %s in #%s: %s", d, prev,
                             PROMPT_RE.sub("", u).strip().split("\n")[0][:80])
                    if re.search(r"you unlock|\*click\*|click", u, re.I):
                        self.cmd(f"open {d}")
                        continue
                    self.block(prev, d, "locked")
                    return False
                continue
            if CHANCE_FAIL.search(t):
                log.info("%s from #%s failed by chance; retrying", d, prev)
                if "climb" in low:
                    self.state.setdefault("climbs", {})[prev] = d
                    self.mark_pit(prev)
                    if self.take_flight():
                        continue    # flying gets past the climb
                if self.hp < self.maxhp * 0.4 or self.climb_skill() == 0:
                    return False    # each fall hurts; heal up and try again later
                continue
            if "too exhausted" in low:
                self.mv = 0
                self.rest(in_place=True)    # no movement left: recover it here
                continue
            if "you are sleeping" in low or "nah" in low or "you are resting" in low \
                    or "in your dreams" in low:
                self.cmd("wake")
                self.cmd("stand")
                continue
            if self.fighting or "no way!  you are still fighting" in low:
                self.fight_loop(None)
                return False
            if "cannot go that way" in low:
                # replies can lag a command behind: the prompt's vnum says which
                # room refused us; a refusal elsewhere says nothing about this exit
                vn = re.findall(r"<#(-?\d+)>", t)
                if vn and prev and vn[-1] != prev:
                    log.info("%s refused in #%s, not #%s: replies lagging; re-placing",
                             d, vn[-1], prev)
                    self.room = None
                    self.localize()
                    self.mark_trapdoor(prev)
                    return False
                if self.open_hidden(prev, d):
                    continue
                # an exit we've walked before doesn't vanish: in a lag cascade we
                # can be wrong about where we are without the prompt showing it
                r = self.map.rooms.get(prev, {})
                if r.get("exits", {}).get(d) not in (None, "X") and d not in r.get("assumed", []):
                    # ...but one refused again and again from the same room is gone
                    # for now (in the dark Upper Reaches, #16311 west refused 3500
                    # times in an hour): block it until the next level
                    key = (prev, d)
                    self.refusals[key] = self.refusals.get(key, 0) + 1
                    if self.refusals[key] >= 3:
                        del self.refusals[key]
                        r["blocked"][d] = {"why": "refused 3 times", "level": self.level - 4}
                        log.info("blocked #%s %s: refused 3 times though walked before; "
                                 "retry next level", prev, d)
                        return False
                    log.info("%s from #%s refused but walked before: re-placing", d, prev)
                    self.room = None
                    self.localize()
                    return False
                self.block(prev, d, "no exit", permanent=True)
                return False
            refusal = next((l.strip() for l in PROMPT_RE.sub("", t).split("\n")
                            if MOVE_REFUSAL.search(l)), None)
            if not re.search(MOVE_RESULT, t, re.M) or not refusal:
                # no recognisable answer (lag, or async noise): check where we are
                lt = self.cmd("look", expect=r"^Exits:")
                info = self.parse_room(lt)
                if info and prev and info["sig"] != self.map.rooms[prev]["sig"]:
                    self.localize(prev, d, lt)
                    return expect_room in (None, self.room)
                if CHANCE_FAIL.search(lt):
                    continue    # a late "lose your grip": lag after a fall
                if refusal:
                    self.block(prev, d, refusal[:80])   # still here, and told why
                    return False
                # still here: something unusual stopped us ("You are not ready
                # to go down that path."); treat it as blocked for now
                lines = [l.strip() for l in PROMPT_RE.sub("", t).split("\n") if l.strip()]
                # someone else's comings and goings aren't a refusal: a lagged
                # move answered only by "a small child arrives from the south."
                # blocked Blackmoor's #16999 west (the scroll shop's street)
                # until L53, and a landing bought no scrolls (21:13 on 12-12)
                lines = [l for l in lines if not re.search(
                    r"\b(arrives|leaves|has arrived|has left|wanders|flies|flutters) "
                    r"(from|in|off|away|north|south|east|west|up|down|northeast|northwest|"
                    r"southeast|southwest)\b|\b(has arrived|has left)\.?$", l, re.I)]
                if not lines and "Exits:" not in lt:
                    # not even the look was answered: the server itself has gone
                    # quiet (12:54-13:05 on day 6), which blocked #2202 northeast,
                    # the only way off the Myrlith pier, until the next level
                    return False
                # silence is usually lag, and a line that is no refusal we know
                # is usually someone else's business (a growl, a shout): only
                # give up after a few tries from the same room
                k = (prev, d)
                self.silent[k] = self.silent.get(k, 0) + 1
                if self.silent[k] < (4 if not lines else 3):
                    return False
                self.block(prev, d, (lines[0] if lines else "no response")[:80])
                return False
            self.block(prev, d, refusal[:80])
            return False
        return False

    def block(self, rid, d, why, permanent=False):
        if rid is None:
            return
        if "can't see a thing" in why:
            # blind, not blocked: a tower guard's blindness at 17:13 on 11-30
            # shut #18040 west (the tower) until the next level
            self.blind_until = time.time() + 60
            return
        r = self.map.rooms[rid]
        if permanent:
            r["exits"][d] = "X"
            if d in r["assumed"]:
                r["assumed"].remove(d)
        else:
            r["blocked"][d] = {"why": why, "level": self.level}
        log.info("blocked #%s %s: %s", rid, d, why)

    def walk(self, steps, stop_for_mobs=True, urgent=False):
        for d, target in steps:
            if self.fighting:
                self.fight_loop(None)
            # urgent trips (water, food, healing) go even when hurt
            if not urgent and not self.ok_to_travel():
                return False
            if self.mv < 5:
                self.rest(in_place=True)
            # rooms reopened in the last two levels (quarantined after a flee or
            # death) are entered rested: at L26 it walked into the Pack's burrows
            # (#4567, shut since 11-08) at 273/390 hp and Kadishar ambushed it,
            # a 0-xp fight that ended at 79 hp (11-20)
            r = self.map.rooms.get(target) if target else None
            # ...and first_areas rooms whatever their rating: at L48 the Sands'
            # 45 fell under level - 2, the rule went quiet, and at 01:00 on 12-13
            # it walked on at 684/906 into a yellow dragon (3,400 hp, breath
            # ~180): two flees and a scroll read in combat at 147 hp (-1.08M)
            first = r and r.get("area") in self.cfg.get("first_areas", [])
            if not urgent and r and (0 < r.get("danger_level", 0) >= self.level - 2 or first) \
                    and self.hp < 0.9 * self.maxhp and not self.fighting:
                # in a first_areas area (the Sands, rated 45 = L47 - 2) this slept
                # in place at 70-90%: at 09:08 and 10:11 on 12-12 it lay down at
                # 639/851 and 659/845, a yellow dragon and a troll found it asleep,
                # and both fights ended in flees (2 x 194,610). There, below 80%
                # read the scroll home; above it walk on awake
                here_area = (self.map.rooms.get(self.room) or {}).get("area")
                if here_area in self.cfg.get("first_areas", []) and self.map.fence is not None:
                    if self.hp < 0.8 * self.maxhp and self.recite_return(
                            f"hp {self.hp}/{self.maxhp} in {here_area}: no sleeping there"):
                        return False
                else:
                    log.info("hp %d/%d: resting before #%s (shut until L%d)",
                             self.hp, self.maxhp, target, r["danger_level"])
                    self.rest()
                    return False
            if not self.move(d, expect_room=target):
                return False
            if self.fighting:
                self.fight_loop(None)
            if getattr(self, "light_out", False) and not urgent:
                return False  # step() lights a spare before we go on in the dark
            if stop_for_mobs and self.pick_target():
                return False  # let main loop fight
        return True

    # ---------------------------------------------------------------- combat
    def take_link(self, cmd, expect_room=None):
        """Take a config bribe_links step: e.g. "give 1 cp tredric" on Blackmoor
        Pier (his bribe_prog mptransfers us to Elaevyan's docks, #1931). On a
        refusal (no coins, no ferryman) block it for an hour."""
        prev = self.room
        link = cmd
        if cmd.startswith("fly "):
            # "fly up": an EX_FLY exit (Blackmoor Square #16928 up to Ouranos,
            # 12-18). Recite a scroll of flying (WANTS keeps one), then go
            fly = self.fetch(WANTS[2][1])
            if not fly:
                # a late reply (who, a title) shifts the listings by one and the
                # bag reads as the pack: at 02:53 on 12-19 two scrolls were in
                # it. Let the stream settle and look again
                self.read(timeout=1.5)
                fly = self.fetch(WANTS[2][1])
            if not fly:
                log.info("link %r in #%s: no scroll of flying", cmd, prev)
                if prev in self.map.rooms:
                    self.map.rooms[prev]["blocked"][cmd] = {"why": "no flying scroll",
                                                            "level": self.level - 4}
                    # retry in 10 minutes, not the hour a refusal gets, and shop
                    # now: at 02:13 on 12-18 it reached #16928 with none left
                    self.link_blocked_at = time.time() - 3000
                self.last_shop_trip = 0
                return False
            r = PROMPT_RE.sub("", self.use_item("recite", fly) or "").strip()
            log.info("recite %s in #%s: %s", fly, prev, r.replace("\n", " / ")[:100])
            self.inventory()
            cmd = cmd.split(None, 1)[1]
        t = self.cmd(cmd, timeout=10, expect=r"^Exits:|don't have|isn't here|aren't here|"
                                             r"They aren't|Give what|can't|need to fly")
        first = PROMPT_RE.sub("", t).strip().split("\n")
        log.info("bribe link %r in #%s: %s", cmd, prev, " / ".join(first[:2])[:120])
        self.room = None
        self.localize()
        if self.room == prev or self.room is None:
            if prev in self.map.rooms:
                self.map.rooms[prev]["blocked"][link] = {"why": "bribe refused", "level": self.level - 4}
                self.link_blocked_at = time.time()
            return False
        if expect_room and self.room != expect_room:
            log.info("expected #%s but in #%s", expect_room, self.room)
            return False
        return True

    def mob_keyword(self, line):
        """Return a keyword that `consider` accepts for this room line, '' if it
        is not a mob. Cached forever per distinct line."""
        cache = self.state["mob_lines"]
        # config line_keywords: [{"line": regex, "kw": keyword}] for mobs whose
        # room line shares no word with their name. Ouranos' "This woman dwarf
        # carries muffins" is "A Dwarven Villager" to consider, so the subject
        # test below cached kw "" for all five earners (12-18)
        lk = next((e for e in self.cfg.get("line_keywords", [])
                   if re.search(e["line"], line, re.I)), None)
        if lk and (cache.get(line) or {}).get("kw") != lk["kw"]:
            t = self.cmd(f"consider {lk['kw']}")
            if "not here" in t.lower() or "consider what" in t.lower():
                return ""       # not cached: try again when it's here
            con = None if self.hallucinating() else self.score_consider(t, line)
            cache[line] = {"kw": lk["kw"], "con": 6, "lvl": 0} if con is None else \
                {"kw": lk["kw"], "con": con, "lvl": self.level,
                 "exp": self.con_parts[0], "str": self.con_parts[1]}
            return lk["kw"]
        if line in cache:
            return cache[line]["kw"]
        words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'-]+", line)]
        cands = []
        for w in words:
            w = w.strip("'")
            if len(w) >= 2 and w not in STOPWORDS and w not in cands:
                cands.append(w)
        kw = ""
        line_words = set(words)
        for w in cands[:5]:
            t = self.cmd(f"consider {w}")
            if "not here" in t.lower() or "consider what" in t.lower():
                continue
            if "yourself" in t.lower():
                continue
            # the keyword must pick out *this* mob: the consider subject
            # ("a hobgoblin sergeant is ...") has to come from this line
            first = PROMPT_RE.sub("", t).strip().split("\n")[0]
            subject = re.split(r" is | looks | would | has ", first)[0].lower()
            subj_words = set(re.findall(r"[a-z][a-z'-]+", subject)) - {"a", "an", "the"}
            if subj_words and not subj_words <= line_words:
                continue
            kw = w
            con = None if self.hallucinating() else self.score_consider(t, line)
            # garbled: count it as dangerous but unrated (lvl 0) so it's checked again
            cache[line] = {"kw": kw, "con": 6, "lvl": 0} if con is None else \
                {"kw": kw, "con": con, "lvl": self.level,
                 "exp": self.con_parts[0], "str": self.con_parts[1]}
            return kw
        cache[line] = {"kw": "", "con": None}
        return ""

    # Seen on DoD: "X is slightly more experienced and looks about as strong as
    # you.", "X is slightly more experienced but looks somewhat weaker than you.",
    # "X is extremely experienced and is built like a fortress."  Order matters:
    # specific phrases first.  Anything unrecognised is treated as dangerous.
    EXP_PHRASES = [
        (r"you are far more experienced|far less experienced|much less experienced|"
         r"\bis not nearly as experienced|"
         r"extremely inexperienced|very inexperienced|naked and weaponless|no match for you", -3),
        (r"slightly less experienced|somewhat less experienced", -1),
        (r"you are more experienced|not nearly as experienced as you|"
         r"less experienced|easy kill", -2),
        (r"you are not nearly as experienced", 2),
        (r"extremely experienced|incredibly|vastly|great teacher|godlike|"
         r"death will thank", 5),
        (r"far more experienced|much more experienced", 3),
        (r"slightly more experienced|somewhat more experienced", 1),
        (r"more experienced", 2),
        (r"about as experienced|just about as experienced|equally experienced|"
         r"same experience|perfect match", 0),
    ]
    STR_PHRASES = [
        # "X is extremely experienced and would require a bit of luck to take
        # down." / "...a lot of luck and equipment to take down."
        # do_consider: max_hit over ours by /6 > 150 "lot of luck", > 200 "looks
        # very powerful", above that "built like a fortress"
        (r"lot of luck and equipment|looks very powerful", 4),
        (r"bit of luck", 2),
        (r"built like a fortress|much stronger|far stronger|extremely strong|"
         r"vastly stronger|crush you|towers over", 3),
        (r"slightly stronger|somewhat stronger", 1),
        (r"much weaker|far weaker|feeble|puny|frail|feather", -3),
        (r"slightly weaker|somewhat weaker", -1),
        (r"weaker", -2),
        (r"stronger", 2),
        (r"about as strong|evenly matched", 0),
    ]

    def score_consider(self, text, line=""):
        low = text.lower()
        exp = st = None
        for pat, v in self.EXP_PHRASES:
            if re.search(pat, low):
                exp = v
                break
        for pat, v in self.STR_PHRASES:
            if re.search(pat, low):
                st = v
                break
        if exp is None or st is None:
            first = text.strip().split("\n")[0][:160]
            unk = self.state["consider_unknown"]
            if first not in unk and len(unk) < 200:
                unk.append(first)
                log.info("unrecognised consider text: %s", first)
        self.con_parts = (exp, st)
        if exp is None and st is None:
            return None     # no rating in it at all: noise ("a carrion crawler leaves north.")
        return (exp if exp is not None else 3) + (st if st is not None else 3)

    def fight_paid(self, ft, tnl):
        """A fight just ended: mark its area paid if tnl fell 3k+ (or we
        levelled). Most xp is damage xp now, and fights a mob starts never
        reached the kill-message test: on 12-01 Arravale's bristle boar
        (#21071) paid 78-128k a fight (kill message 15k) but Arravale stayed
        off paid_areas, patrolled every 30 min while the tower got 8."""
        tnl0, lvl0, area = ft[:3]
        room = ft[3] if len(ft) > 3 else None
        if tnl0 is None or not area:
            return
        # a level gained in the fight: tnl jumps up, and the prompt's can be
        # read before the level's. At 00:54 on 12-26 the L79 kill read as
        # "paid -17768983", the round's pay check took that for a mob the game
        # still listed (x10), and the hold, a filler sweep and the kill-cap
        # trip home cost 43 minutes
        levelled = self.level > lvl0 or (tnl is not None and tnl > tnl0)
        gain = None if levelled or tnl is None else tnl0 - tnl
        self.last_gain = (time.time(), gain)      # for note_line_kill
        # what the kill was worth, by kind, for the kill-cap logic
        # (rotation_wanted): best_xp was only set by fights we started, so the
        # boar (it always attacks first) was never seen as an earner, and at
        # x31 on 12-02 nothing rotated it off the list
        dead = getattr(self, "dead_kind", None)
        began = getattr(self, "combat_began", (0, 0))[0]
        if gain and dead and getattr(self, "last_dead_at", 0) >= began:
            best = self.state.setdefault("best_xp", {})
            best[dead] = max(best.get(dead, 0), gain)
            if gain >= BRAVE_PAID_XP:
                self.state.setdefault("earned_at", {})[dead] = time.time()
        if levelled or (gain or 0) >= BRAVE_PAID_XP:
            self.state.setdefault("paid_areas", {})[area] = time.time()
            if room:
                self.state.setdefault("paid_rooms", {})[room] = time.time()
            log.info("fight paid %s xp in %s", gain if gain is not None else "a level", area)

    def worn_out(self, rid):
        """Killing in one area for long enough stops giving experience ("You
        receive 0 experience points."). That area pays again after 50 kills in
        other areas."""
        area = self.map.rooms.get(rid, {}).get("area")
        # config peaceful_areas: towns whose guards turn on us for killing
        # townsfolk (Knat: 4 flees in one visit); pass through, never hunt
        return area is not None and (area in self.state.get("worn_areas", {})
                                     or self.peaceful(area))

    def saving_for_fare(self):
        """Coin-farming mode while alignment needs lowering: on when it can't pay
        one trip (fare + 20 cp), or at the cap with less than five trips' worth;
        off once it has five (5 x 50 + 20 cp, about 1000 -> 815 in child kills,
        after which Knat's citizens lower it on foot). While on, it grinds coins
        even below the cap and doesn't sail: on 11-12 a death left it at 950
        with 0 cp, unable to grind or sail, resting for an hour."""
        if not self.align_hunting():
            return False
        if self.state.get("alignment", 0) < 1000 and self.good_on_foot():
            # good prey on foot needs no fares, and coin kills raise alignment:
            # at 667 on 11-12 it went coin farming with Knat's citizens in reach
            self.state["coin_farming"] = False
            return False
        fares = [f.get("copper", 50) for f in self.state.get("fares", {}).values()] or [50]
        total = self.state.get("copper", 0) + self.state.get("bank_cp", 0)
        target = 5 * min(fares) + 20
        if total < min(fares) + 20 or (self.state.get("alignment", 0) >= 1000 and total < target):
            if not self.state.get("coin_farming"):
                log.info("coin farming until %d cp (have %d)", target, total)
            self.state["coin_farming"] = True
        elif total >= target:
            self.state["coin_farming"] = False
        return bool(self.state.get("coin_farming"))

    def brave_areas(self):
        return self.cfg.get("brave_areas", [])

    def home_side(self):
        """Rooms reachable on foot from the recall room (Hilorex's isle and the
        sewers), by any known exit, whatever their level. Cached 10 minutes."""
        cache = getattr(self, "_home_side", (0, set()))
        if time.time() - cache[0] < 600 and cache[1]:
            return cache[1]
        # Hilorex's isle, not recall_room: a failed recite in the Fields of the
        # Jihad made #5631 the "recall point" (11-27), and from there every room
        # was home side
        start = HOME_ROOM
        seen = {start} if start in self.map.rooms else set()
        q = list(seen)
        while q:
            for t in self.map.rooms[q.pop()]["exits"].values():
                if t and t != "X" and t in self.map.rooms and t not in seen:
                    seen.add(t)
                    q.append(t)
        mainland = set(self.map.rooms) - seen
        self._home_side = (time.time(), seen)
        self._mainland = mainland
        return seen

    def home_link(self, rid):
        """The exits from the recall room to rid, as "#a dir #b ...", for the log."""
        start = HOME_ROOM
        prev, q = {start: None}, [start]
        while q:
            cur = q.pop(0)
            if cur == rid:
                out = []
                while prev[cur]:
                    cur, d = prev[cur]
                    out.append("#%s %s" % (cur, d))
                return " ".join(list(reversed(out))[-12:])
            for d, t in self.map.rooms[cur]["exits"].items():
                if t and t != "X" and t in self.map.rooms and t not in prev:
                    prev[t] = (cur, d)
                    q.append(t)
        return "no link"

    def on_mainland(self, rid=None):
        rid = rid or self.room
        return bool(rid) and rid in self.map.rooms and rid not in self.home_side()

    def hold_one_round_killers(self):
        """Keep shut, a level at a time, the avoid-range rooms whose note records
        a one-round hit until max hp is HIT_MARGIN times it. A level adds ~6 hp:
        Draywin (249 hp in a round, deaths at L19 and L26) would have reopened at
        L35 with 476 hp, two of its rounds."""
        key = (self.level, self.maxhp)
        if self.maxhp <= 1 or getattr(self, "_hold_key", None) == key:
            return
        self._hold_key = key
        held = 0
        for r in self.map.rooms.values():
            hit = r.get("avoid_hit")
            if hit and self.maxhp < HIT_MARGIN * hit and r.get("avoid_until", 0) <= self.level:
                r["avoid_until"] = self.level + 1
                r["danger_level"] = max(r["danger_level"], self.level + 1)
                held += 1
        if held:
            log.info("holding %d rooms shut: one-round hits over %d hp (max hp %d)",
                     held, int(self.maxhp / HIT_MARGIN), self.maxhp)

    def update_fence(self):
        """While a mainland stay runs, keep every walk on the mainland: on
        landing the grind used to walk straight home (#16835 west -> #1716) to
        the isle's 0-xp orc thieves. A stay ends after MAINLAND_GAP with no kill
        there worth BRAVE_PAID_XP, after MAINLAND_MAX, or when favor runs low."""
        now = time.time()
        st = self.state
        # time offline isn't time on the stay: the 27-hour outage from 11-29
        # 12:07 ended a paying tower stay as "no kill worth 3000 xp in 75 min"
        # the moment we logged back in, and cost a 3-hour cooldown
        gap = now - st.get("fence_checked", now)
        st["fence_checked"] = now
        # only the gap across a login: a long rest in a healer room isn't
        # offline time (17:37 on 11-30 moved the clocks 10 min for one)
        if self.__dict__.pop("just_logged_in", False) and gap > 600:
            for k in ("stay_start", "mainland_paid_at", "stay_ended"):
                if st.get(k):
                    st[k] += gap
            log.info("offline %d min: stay clocks moved on by that much", gap // 60)
        if not self.room or self.room not in self.map.rooms:
            return      # lost: keep whatever fence there is until we localize
        if not self.on_mainland():
            if st.get("stay_start"):
                # at 23:35 on 11-27 the first stay ended at #21011 (Arravale) as
                # "home side" though the saved map has no such link: wait a
                # minute on this side before believing it, and log the link
                since = self.__dict__.setdefault("home_since", now)
                if now - since < 60:
                    return
                log.info("mainland stay interrupted: back on the home side (#%s) via %s",
                         self.room, self.home_link(self.room))
                # a restart, recall or scroll brought us home while the mainland
                # still paid: no cooldown, mainland_trip sails straight back.
                # The last stay's stay_ended must go too: on 12-03 an 11-hour
                # outage shifted it to 05:36, and the login at home (07:50)
                # sat out a 3-hour MAINLAND_REST from it with the boar at x7
                st.pop("stay_start", None)
                st.pop("stay_ended", None)
                st["mainland_paid_at"] = now
            self.__dict__.pop("home_since", None)
            self.map.fence = None
            return
        self.__dict__.pop("home_since", None)
        if not st.get("stay_start"):
            if now - st.get("stay_ended", 0) < self.mainland_rest() or self.favor_low():
                self.map.fence = None
                return
            st["stay_start"] = now
            st.pop("stay_end_capped", None)
            st["mainland_paid_at"] = now
            st.pop("stay_tnl_mark", None)
            log.info("mainland stay: hunting the mainland while it pays (under %d xp "
                     "earned in %d min ends it)", STAY_PAY_XP, MAINLAND_GAP // 60)
        # the stay's real pay: tnl falling (or a level gained) since the last mark
        if self.tnl is not None:
            mark = st.get("stay_tnl_mark")
            if not mark or mark[1] != self.level or mark[0] < self.tnl:
                if mark and mark[1] < self.level:
                    st["mainland_paid_at"] = now
                st["stay_tnl_mark"] = [self.tnl, self.level]
            elif mark[0] - self.tnl >= STAY_PAY_XP:
                st["mainland_paid_at"] = now
                st["stay_tnl_mark"] = [self.tnl, self.level]
        why = None
        # count the stay's flees: each costs favor and ~45k xp
        lf = st.get("last_flee", 0)
        if lf > st["stay_start"] and lf != st.get("stay_flee_seen"):
            st["stay_flee_seen"] = lf
            st["stay_flees"] = st.get("stay_flees", 0) + 1
        if lf <= st["stay_start"]:
            st["stay_flees"] = 0
        if st.get("stay_flees", 0) >= MAINLAND_FLEES:
            why = "%d flees" % st["stay_flees"]
        elif now - st.get("mainland_paid_at", now) > MAINLAND_GAP:
            why = "under %d xp earned in %d min" % (STAY_PAY_XP, MAINLAND_GAP // 60)
        elif self.stay_worn() and now - st.get("worn_since", now) > WORN_HOME \
                and st.get("copper", 0) + st.get("bank_cp", 0) >= WORN_MIN_CP:
            log.info("the stay's earners are worn: %s", self.worn_report())
            st.pop("worn_since", None)
            why = "kill cap"
        elif (self.capped_far() and now - st.get("mainland_paid_at", now) > CAPPED_FAR_GAP) or (
                self.rotation_wanted() and now - st.get("mainland_paid_at", now) > CAPPED_GAP):
            # the earners are on the kill cap and the mainland has few other
            # kinds to push them off: go home (20 kinds in 25 min on 12-01) and
            # come back, rather than wait out MAINLAND_GAP on 5-9k boar fights
            # or straight away from CAPPED_KILLS: at x13-16 the boar's 15-34k
            # fights still made 30k every 20 min (02:00 on 12-02), ~250k/h
            # against ~500k/h for a fresh list, trip home included
            why = "kill cap"
        elif now - st["stay_start"] > MAINLAND_MAX:
            why = "%d hours up" % (MAINLAND_MAX // 3600)
        elif self.favor_low():
            why = "favor low"
        if why:
            log.info("mainland stay over (%s): heading home", why)
            # no cooldown for low favor: mainland_trip waits for favor itself, and
            # on 11-28 favor was back to loved at 09:04 while the 3-hour rest from
            # 08:43 kept it idle at home until 11:43
            if why != "favor low":
                # a stay that never paid once: at L51 on 12-17 five ran dry in a
                # row, each a 50 cp fare, while the khopesh waited on 181 cp
                dry = why.startswith("under") \
                    and st.get("mainland_paid_at", 0) - st.get("stay_start", 0) < 5
                st["dry_stays"] = st.get("dry_stays", 0) + 1 if dry else 0
                st["stay_ended"] = now
                st["stay_end_why"] = why
                st["stay_end_capped"] = self.rotation_wanted()
            st.pop("stay_start", None)
            self.map.fence = None
            # read a scroll home rather than walk to Blackmoor and sail: 23 cp
            # against a 50 cp fare and a long walk. At 22:28 on 12-07 the kill-cap
            # ending walked 29 steps at 304/687 hp through the tunnels, the
            # trapper ambushed it in #1058 and hunted it: two flees (155k each)
            if not self.fighting and self.room in self._mainland \
                    and self.have(WANTS[1][1]) >= 2:
                self.recite_return(f"stay over ({why}): a scroll home, not the walk and fare")
            return
        self.home_side()
        back = self.returnable()
        self.map.fence = {r for r in self._mainland if r in back} if back else self._mainland
        if self.room not in self.map.fence:
            # already in a pocket: let walks out of it through
            self.map.fence = set(self._mainland)

    def mainland_rest(self):
        """Cooldown after a stay. A stay that ended only because MAINLAND_MAX was
        up was still paying (on 11-28 the tower paid ~1.3M from 12:37 to 14:37),
        so the 3-hour rest at the 0-xp home isle wasted it: wait MAINLAND_MAX_REST.
        A stay ended by the pre-11-28 code has no stay_end_why; treat it as the
        8-hour ending (a dry ending is still held back by HOME_DRY_GAP)."""
        why = self.state.get("stay_end_why", "hours up")
        if "hours up" in why:
            return MAINLAND_MAX_REST
        if self.state.get("dry_stays", 0) >= DRY_STAYS:
            return DRY_STAYS_REST
        # dry because its earners were capped by the kill tracker (12-01: the
        # boar at x18 paid 5-9k a fight, down from 128k). Kills of other kinds
        # at home push them off the list; once none is capped, go back
        if self.state.get("stay_end_capped") and not self.rotation_wanted():
            # rotation done: no rest at all. On 12-04 the capped ending at 03:29
            # rotated on the mainland itself (tower folk, drows) by ~03:47, then
            # sailed home and straight back (stay again 03:59): start it here
            return 0
        # a flees ending with favor still good: favor_low() holds the trip back
        # by itself, and from L40 home pays 0. After the 17:15 (12-15) ending,
        # favor loved, the 3-hour rest idled at home until 20:15
        if "flees" in why and self.level >= 40 and not self.favor_low():
            return MAINLAND_DRY_REST
        if why.startswith("under") and self.level >= 40:
            # a dry ending: from L40 home pays nothing and the tunnels refill in
            # 10-15 min. On 12-08 the 22:57 dry ending (the tunnels shut by a
            # lightning death's quarantine) kept it grinding 0 xp at home for 3 h
            return MAINLAND_DRY_REST
        return MAINLAND_REST

    def returnable(self):
        """Mainland rooms with a walk back to Blackmoor's fountain (MAINLAND_ANCHOR)
        at our level, cached 2 minutes. Flee quarantines shut Shadow Wood's
        #4616-4620 to L34, and on 11-28 the stay patrol walked into the pocket
        beyond (#4606-4609) and could only read a scroll out for water."""
        cache = getattr(self, "_returnable", (0, None))
        if time.time() - cache[0] < 120 and cache[1]:
            return cache[1]
        rooms = self.map.rooms
        if MAINLAND_ANCHOR not in rooms:
            return None
        rev = {}
        for rid, r in rooms.items():
            for d, t in r["exits"].items():
                if t and t != "X" and t in rooms:
                    rev.setdefault(t, []).append((rid, d))
        # bribe links too: Willowland's way back is Bareb's ship (#1931 -> #17031).
        # Without it the stay fence left Willowland out, and after the 05:22
        # restart on 12-17 the stay patrolled the tunnels and Arravale instead
        for rid, cmds in self.map.links.items():
            for c, t in cmds.items():
                if rid in rooms and t in rooms:
                    rev.setdefault(t, []).append((rid, c))
        lvl = self.level
        seen, q = {MAINLAND_ANCHOR}, [MAINLAND_ANCHOR]
        while q:
            cur = q.pop()
            for src, d in rev.get(cur, []):
                if src in seen or not self.map.passable(src, lvl):
                    continue
                b = rooms[src]["blocked"].get(d)
                if b and lvl < b["level"] + 5:
                    continue
                seen.add(src)
                q.append(src)
        self._returnable = (time.time(), seen)
        return seen

    def mainland_trip(self):
        """Home stopped paying (no kill worth BRAVE_PAID_XP in HOME_DRY_GAP):
        sail to Blackmoor for a mainland stay. True if it sailed."""
        now = time.time()
        # sail_hp (0.75, was 0.9): the ~4.5 min crossing is spent asleep (the
        # ship sleeps us; ~35 hp/min), and walk() rests at Blackmoor to 90%
        # before the Sands anyway. At 90% each Sands visit (one fight, a scroll
        # home at ~60%) slept ~8 min at #1730 first (18:03-18:12 on 12-12)
        # the mainland was still paying when we left it (a restart or a recall
        # brought us home): go straight back
        cut_short = now - self.state.get("mainland_paid_at", 0) < MAINLAND_GAP
        # a stay that ran dry on capped earners, now pushed off the kill list
        # by home kills: the mainland pays again, whatever home's last 3k kill
        if self.state.get("stay_end_capped") and not self.rotation_wanted():
            cut_short = True
        # a stay still open (update_fence waits a minute before believing we're
        # home) keeps the mainland fence: no path to the ship, and the failed try
        # held off the next for 30 min (20:18 on 11-30)
        # an earner still on the kill cap: the stay would end on landing
        # ("kill cap"), so kill other kinds here first. An "hours up" ending
        # (20-minute rest) with the boar at x20 would sail for nothing
        if self.on_mainland() or self.favor_low() or self.need_favor() \
                or self.state.get("stay_start") or self.rotation_wanted(CAPPED_KILLS) \
                or (now - self.state.get("paid_at", 0) < HOME_DRY_GAP and not cut_short) \
                or now - self.state.get("stay_ended", 0) < self.mainland_rest() \
                or now - getattr(self, "last_mainland_try", 0) < 1800 \
                or self.hp < self.cfg.get("sail_hp", 0.75) * self.maxhp \
                or "Blackmoor" not in self.state.get("fares", {}):
            return False
        self.last_mainland_try = now
        # fed and watered first, as for the light trip: the mainland's water and
        # food are a walk from the landing
        if now - getattr(self, "last_fill", 0) > 900:
            both = lambda rid: self.water_source(rid) is not None and self.is_food_room(rid)
            fpath = self.map.path_to(self.room, both, self.level)
            if fpath is not None and len(fpath) <= 40:
                if fpath:
                    self.walk(fpath, stop_for_mobs=False)
                if both(self.room or ""):
                    self.fill_up()
                self.last_fill = now
        log.info("home pays nothing (no kill worth %d xp in %d hours): sailing for a mainland stay",
                 BRAVE_PAID_XP, HOME_DRY_GAP // 3600)
        # carry the scroll money too: keep=60 landed it with 60 cp, under
        # SHOP_RESERVE (100), so the shop sold it nothing and the Sands were off
        # (16:13 bought 1 scroll, 16:32 none, on 12-12; 9k cp sat in the bank)
        short = max(0, WANTS[1][2] - self.have(WANTS[1][1]))
        if self.try_voyage(dest="Blackmoor", keep=max(60, SHOP_RESERVE + 23 * short)):
            self.voyage_fails = 0
            # the 30-minute hold is for failed tries: after a sailing that worked,
            # the Sands' one-fight visits (a scroll home below 70%) sat 17 min on
            # the 0-xp home isle waiting it out (01:16-01:33 on 12-12)
            self.last_mainland_try = 0
            # landing at Blackmoor, by the scroll shop: buy before the Sands. With
            # the quick sailings the 30-minute shopping_trip never fell on a
            # landing, and the four scrolls bought at 01:57 were gone by 03:46
            if self.have(WANTS[1][1]) < WANTS[1][2]:
                self.last_shop_trip = 0
            return True
        # a lagged step on the way to the dock (08:02 on 12-06: "didn't reach
        # the dock #2282 (in #2252)") held the next try off 30 minutes. Try
        # again in 2 minutes, up to three times running, then fall back
        self.voyage_fails = getattr(self, "voyage_fails", 0) + 1
        if self.voyage_fails <= 3:
            self.last_mainland_try = now - 1800 + 120
        else:
            self.voyage_fails = 0
        log.info("mainland trip: no voyage (try %d)", self.voyage_fails)
        return False

    def brave_dry(self):
        """The brave areas stopped paying: no kill there worth BRAVE_PAID_XP in
        BRAVE_DRY_GAP. At L29 the sewers' lizardmen, rat ghosts and wraiths fell
        to 0-2k and orc thieves hit the kill cap, and from 11-22 06:00 to 11-23
        22:30 the sewer-only patrol rested ~40 hours for ~11k xp, never reaching
        the voyage below it. Then hunt elsewhere for BRAVE_DRY_REST, and give
        them a fresh BRAVE_DRY_GAP to prove themselves after."""
        now = time.time()
        until = self.state.get("brave_dry_until")
        if until:
            if now < until:
                return True
            self.state.pop("brave_dry_until", None)
            self.state["brave_paid_at"] = now
            log.info("brave areas: trying them again")
            return False
        if now - self.state.get("brave_paid_at", 0) > BRAVE_DRY_GAP:
            self.state["brave_dry_until"] = now + BRAVE_DRY_REST
            log.info("brave areas dry: no kill worth %d xp there in %d hours; hunting elsewhere for %d",
                     BRAVE_PAID_XP, BRAVE_DRY_GAP // 3600, BRAVE_DRY_REST // 3600)
            return True
        return False

    def brave_lines(self):
        """Mob lines last seen in a config brave_areas room, cached 5 minutes."""
        cache = getattr(self, "_brave_lines", (0, set()))
        if time.time() - cache[0] < 300:
            return cache[1]
        areas = set(self.brave_areas())
        lines = {t for r in self.map.rooms.values() if r.get("area") in areas
                 for t in r["things"]} if areas else set()
        self._brave_lines = (time.time(), lines)
        return lines

    def light_coins(self):
        """Out of light with no spare and short of a voyage to a light shop:
        kill beaten-often mobs for their coins (orc thieves ~5 cp). With 64 cp
        and the lantern burnt out it patrolled for an hour on 11-13, 4 kills."""
        if "light" not in getattr(self, "empty_slots", set()):
            return False
        if any(LIGHT_ITEM.search(i) for i in getattr(self, "inv", []) + getattr(self, "bag", [])):
            return False
        fares = [f.get("copper", 50) for f in self.state.get("fares", {}).values()] or [50]
        return self.state.get("copper", 0) + self.state.get("bank_cp", 0) < min(fares) + 20 + 15

    def provision_below(self):
        """Fed, watered and carrying food before the one-way drop. Below there is
        no food or water, and twice on 11-19 (07:02, 07:56) hunger 15 minutes in
        sent it up on a 23 cp scroll with lizardmen still about. Walks to a room
        with food and water (Hilorex's) within 40 steps, fills up and asks for
        food to carry. At most every 15 minutes, so a failure can't loop. True
        if it acted (the next tick goes on down)."""
        if time.time() - getattr(self, "last_provision", 0) < 900:
            return False
        items = self.inventory()[0]
        food = [i for i in items if self.is_food(i)] \
            + [i for i in (self.look_in_bag() if self.has_item(r"bag of holding") else [])
               if self.is_food(i)]
        fed = time.time() - getattr(self, "last_fill", 0) < 600
        if len(food) >= 2 and fed:
            return False
        self.last_provision = time.time()
        both = lambda rid: self.water_source(rid) is not None and self.is_food_room(rid)
        path = self.map.path_to(self.room, both, self.level)
        if path is None or len(path) > 40:
            return False
        log.info("provisioning before the drop: %d steps (carrying %d food)", len(path), len(food))
        self.set_goal("is packing food for the lower sewers")
        if path:
            self.walk(path, stop_for_mobs=False)
        if not both(self.room or ""):
            return True
        self.fill_up()
        self.last_fill = time.time()
        if any("Avatar of" in t and "Hilorex" in t for t in self.map.rooms[self.room]["things"]):
            for _ in range(3):
                if sum(1 for i in self.inventory()[0] if self.is_food(i)) >= 2:
                    break
                got = self.collect_conjured(self.cmd(
                    "say I need food", timeout=6, expect=r"gives you|suddenly appears|copper"))
                if not got:
                    break
        return True

    def coin_short(self):
        """Too poor for the scrolls of return that pay the way out of the lower
        sewers (a scroll trip needs fare + SHOP_RESERVE + 4 x 23 cp): then mobs
        beaten often count as prey for their coins (orc thieves ~5 cp) though
        they pay no experience. From 00:27 to 02:29 on 11-19 it had 0 cp and no
        scroll, and patrolled the empty upper sewers with 0 kills while orc
        thieves and hobgoblins walked the isle. Only the no-experience test is
        relaxed: the alignment guards still apply."""
        if self.have(WANTS[1][1]) >= 2:
            return False
        fares = [f.get("copper", 50) for f in self.state.get("fares", {}).values()] or [50]
        total = self.state.get("copper", 0) + self.state.get("bank_cp", 0)
        return total < min(fares) + SHOP_RESERVE + 4 * 23

    def good_on_foot(self):
        """Is a mob that lowers alignment from here (align_pull < 0) in a room we
        can walk to? Cached for two minutes (prey_ok asks it often)."""
        now = time.time()
        cache = getattr(self, "_good_on_foot", (0, None, False))
        if now - cache[0] < 120 and cache[1] == self.state.get("alignment"):
            return cache[2]
        # only rooms the hunt may fight in, or town streets to sweep: on 11-12
        # Knat's citizens were last seen in safe shops and beside a guard, so this
        # said yes, coin farming stayed off, and with 30 cp (no fare) it slept
        # at #1730 for 50 minutes
        areas = self.good_areas()
        found = bool(self.room) and self.map.path_to(
            self.room, lambda rid: self.good_huntable(rid) or self.sweep_room(rid, areas),
            self.level) is not None
        self._good_on_foot = (now, self.state.get("alignment"), found)
        return found

    def good_huntable(self, rid):
        """A room the alignment hunt may fight in, holding a mob known to lower
        alignment from here (no prey_ok: that asks good_on_foot)."""
        r = self.map.rooms[rid]
        if r["safe"] or (self.worn_out(rid) and not self.town_open(rid)) \
                or r["danger_level"] >= self.level or self.strong_bystander(rid):
            return False
        return any((self.align_pull(l) or 0) < 0 for l in r["things"])

    def good_areas(self):
        """Peaceful towns (align_towns) where a mob known to lower alignment was
        last seen, shops and guarded streets included: Knat's citizens wander."""
        towns = [t.lower() for t in self.cfg.get("align_towns", ["Town of Knat"])]
        brave = set(self.brave_areas())
        # and brave areas: the sewers' slimes lower it, and on 11-14 it waited in
        # raven rooms on the home isle for an hour at 285 instead (no kills)
        return {r.get("area") for r in self.map.rooms.values()
                if any(t in (r.get("area") or "").lower() for t in towns)
                and any((self.align_pull(l) or 0) < 0 for l in r["things"])} | brave

    def sweep_room(self, rid, areas):
        """A street of such a town we may hunt in (no guard, not safe), not swept
        in the last 10 minutes."""
        r = self.map.rooms[rid]
        return r.get("area") in areas and not r["safe"] and r["danger_level"] < self.level \
            and (self.town_open(rid) or r.get("area") in self.brave_areas()) \
            and not self.strong_bystander(rid) \
            and time.time() - self.__dict__.setdefault("swept", {}).get(rid, 0) > 600

    def align_safe(self, line):
        """May we start a fight with this mob without undoing the alignment work?
        Below the 1000 cap only mobs known to lower it, or good-sounding ones not
        yet measured here. Gear hunts killed Tom and Will Stoutly and a hobgoblin
        sergeant on 11-12 (778 -> 820)."""
        if not self.align_hunting() or self.state.get("alignment", 0) >= 1000:
            return True
        if self.saving_for_fare():
            return True     # coin farming: beaten-often mobs, prey_ok decides
        pull = self.align_pull(line)
        return (pull is not None and pull < 0) or (pull is None and bool(GOOD_HINT.search(line)))

    def align_hunting(self):
        """The race is troubled by too good an alignment: hunt good things."""
        return time.time() - self.state.get("race_trouble", 0) < 900 \
            and self.state.get("alignment", 0) > 0

    def town_open(self, rid):
        """A peaceful town room we may hunt good-sounding townsfolk in while the
        alignment needs lowering ("yes you can kill npcs", Gangien 11-10): only
        with no guard in the room (Knat's guards cost 4 flees in one visit)."""
        r = self.map.rooms.get(rid, {})
        area = r.get("area")
        # only towns proven safe (config align_towns, default Knat): a decrepit
        # old beggar in Blackmoor took it to 110 hp and something there to 10
        towns = self.cfg.get("align_towns", ["Town of Knat"])
        return self.align_hunting() and self.peaceful(area) \
            and any(t.lower() in (area or "").lower() for t in towns) \
            and area not in self.state.get("worn_areas", {}) \
            and not any(GUARD_RE.search(l) for l in r.get("things", []))

    def peaceful(self, area):
        """config peaceful_areas, matched as substrings ("Maidens Voyage" covers
        every part of the ship): never start a fight there."""
        return bool(area) and any(p.lower() in area.lower()
                                  for p in self.cfg.get("peaceful_areas", []))

    # ------------------------------------------------------------ kill tracker
    # SMAUG keeps the last N kinds of mob each player killed (pcdata->killed,
    # N = (level+3)*25/50: 13 at L23) with a count, and xp_compute cuts a kill's
    # experience by (20-times)/20, halves it past 10, thirds it past 15 and pays
    # 0 from the 20th. A kind leaves the list only when N other kinds have been
    # killed since. On 11-17 lizardmen went 11k ... 2015, 1129, 615, 154, 0 and
    # the bot marked them "no experience any more" for the rest of L23, then
    # rested for 1.5 hours. The bot mirrors the list by short name ("A lizardman")
    def killtrack_size(self):
        # handler.c add_kill: URANGE(2, (level+3) * MAX_KILLTRACK / LEVEL_AVATAR,
        # MAX_KILLTRACK) with MAX_KILLTRACK 25 and LEVEL_AVATAR MAX_LEVEL - 15 =
        # 100 (mud.h): 14 at L56, 15 at L57. It was // 50 here until 12-18, twice
        # the real list, so rotations killed ~10 kinds more than they needed and
        # kinds the game had already dropped still counted as listed
        return self.cfg.get("killtrack_size") or max(2, min(25, (self.level + 3) * 25 // 100))

    def track_kill(self, name):
        name = name.strip().lower()
        if not name or len(name) > 60:
            return
        kt = self.state.setdefault("killtrack", [])
        for e in kt:
            if e[0] == name:
                e[1] = min(50, e[1] + 1)
                return
        kt.insert(0, [name, 1])
        del kt[self.killtrack_size():]
        # a kind new to the list starts from 0 again, and one pushed off it is
        # fresh: drop their per-line counts
        lk = self.state.get("linekills")
        if lk:
            listed = {e[0] for e in kt}
            for l in [l for l in lk if self.lk_name(l) in (name, None)
                      or self.lk_name(l) not in listed]:
                del lk[l]

    def lk_name(self, key):
        """The short name a linekills key dies as: the room line's, or the name
        itself for "~name" keys (a mob that never shows a room line: the camp
        foreman is invisible until he swings)."""
        return key[1:] if key.startswith("~") else self.state["mob_stats"].get(key, {}).get("name")

    def note_line_kill(self, line):
        """Count a kill by room line. The game counts by vnum, the kill list here
        by short name: Ouranos' cleaner, cook and muffin woman all die as "a
        dwarven villager" (x44 on 12-18 with the three at 16, 14 and 9). A room
        line is as near to a vnum as the bot sees. [kills, best pay, last kill]"""
        lk = self.state.setdefault("linekills", {})
        e = lk.setdefault(line, [0, 0, 0])
        if self.round_kind(self.lk_name(line)):
            # a round's mob is one vnum: kills booked under another key (the
            # ninja leader's first two went down lineless, as "~the ninja
            # leader") are the same count. Split 2 and 7, the stay read 78% of
            # fresh pay at x9 and no sweep was due
            for other in [k for k in lk if k != line and self.lk_name(k) == self.lk_name(line)]:
                o = lk.pop(other)
                e[0], e[1] = e[0] + o[0], max(e[1], o[1])
        was = cap_mult(e[0])
        e[0] += 1
        e[2] = time.time()
        g = self.__dict__.pop("last_gain", None)
        if g and g[1] and g[1] > 0 and time.time() - g[0] < 60:
            # paid far over what its count allows (the roll is +-25%, and a level
            # only lowers pay): the game's list, by vnum, dropped it before ours,
            # by name, did. Three villager vnums and the boys' fill slots ours
            # doesn't count; at 23:45 on 12-18 the drunk "x13 (20%)" paid 160k
            if e[1] and was < 0.3 and g[1] >= 2.2 * was * e[1]:
                log.info("%s paid %d at x%d: fresh again, counting from 1", line[:40], g[1], e[0])
                e[0], e[1] = 1, 0
                name = self.lk_name(line)
                lk = self.state["linekills"]
                for k in self.state.get("killtrack", []):
                    if k[0] == name:
                        k[1] = max(1, sum(v[0] for l, v in lk.items() if self.lk_name(l) == name))
            elif e[0] <= ROUND_BUMP and self.round_kind(self.lk_name(line)):
                # the other way, for a config round's mob (worth capped, so the
                # same at every level it is walked for): a fight pays 0.77-1.28
                # of its worth, never under 0.6 of the best ever seen. Paid less
                # than that for its count: the game still lists it from before
                # our list, by name, dropped it. At 12:03 on 12-19 a monk pushed
                # the foreman off ours at x9; the game kept him to x13, and the
                # sweep stood down on a count of 1-5 while he paid 376k-109k.
                # Count from the lowest the pay allows (ROUND_BUMP at most: a
                # bad reading may start a sweep, not end the stay)
                name = self.lk_name(line)
                top = self.state.get("best_xp", {}).get(name, 0) * self.round_scale(name)
                # ...or 0.85 of the most a fresh fight can pay, from the round's
                # "fresh" (its pay at the cap before the roll: 812,500 for a
                # L47+ mob): the ninja leader's best seen in ten kills was 711k
                # of a possible 1,042k, which read a 280k kill at x10 as x7 and
                # let one more through at x11 (148k)
                fresh = next((r.get("fresh", 0) for r in self.cfg.get("rounds", [])
                              if r.get("kw") and r["kw"] in (name or "")), 0)
                top = max(top, 0.85 * 1.283 * fresh * self.round_scale(name))
                if g[1] < 0.55 * was * top:
                    n = e[0] - 1
                    while n < ROUND_BUMP - 1 and 0.6 * cap_mult(n) * top > g[1]:
                        n += 1
                    if n + 1 > e[0]:
                        log.info("%s paid %d, under its x%d: the game still lists it, counting from %d",
                                 line[:40], g[1], e[0] - 1, n + 1)
                        e[0] = n + 1
                        for k in self.state.get("killtrack", []):
                            if k[0] == name:
                                k[1] = max(k[1], n + 1)
                elif e[0] > 1 and g[1] > 1.2 * was * top:
                    # ...and paid over anything its count allows (the best seen,
                    # 902k, is 1.08 of his worth and a fight tops out at 1.28:
                    # 1.2 leaves no right count that trips this): the game
                    # dropped him since. After "counting from 7" at 15:20 on
                    # 12-19 he paid 772k and 854k, the count ran on to x9 and a
                    # sweep started for an earner the game had at x2
                    n = e[0] - 1
                    while n > 0 and cap_mult(n) * top < g[1]:
                        n -= 1
                    log.info("%s paid %d, over its x%d: the game dropped it since, counting from %d",
                             line[:40], g[1], e[0] - 1, n + 1)
                    e[0] = n + 1
                    for k in self.state.get("killtrack", []):
                        if k[0] == name:
                            k[1] = n + 1
            e[1] = max(e[1], g[1])

    def round_kind(self, name):
        """A mob a config round walks for, while the round runs."""
        return bool(name) and any(r.get("kw") and r["kw"] in name and self.round_live(r)
                                  for r in self.cfg.get("rounds", []))

    def thirst_now(self):
        """Our count of the game's thirst (THIRST_CAP and up: no potion fits).
        Kept from what the game says (stomach_scan) and run down by the clock."""
        v, t = self.state.get("thirst") or (46.0, time.time())  # unknown: nearly full
        if not self.state.get("thirst"):
            self.state["thirst"] = [v, t]
        return max(0.0, v - (time.time() - t) / THIRST_DECAY)

    def thirst_room(self):
        """How many potions thirst leaves room for."""
        return max(0, int(THIRST_CAP - self.thirst_now() + 1e-6))

    def potion_room(self):
        """How many potions the stomach still takes: none while a meal may
        have it at the brim (FOOD_BLOCK)."""
        if time.time() - self.state.get("food_full", 0) < FOOD_BLOCK:
            return 0
        return self.thirst_room()

    def stomach_scan(self, text):
        v = self.thirst_now()
        if "long thirst quenching drink" in text:
            v = 49          # 50, and its first point off lands on 48
        n = len(re.findall(r"^(?:<[^>]*>\s*)*You quaff ", text, re.M))
        near = "nearing its capacity" in text
        if n:
            self.quaff_seen = (time.time(), v + n)
        elif near and time.time() - getattr(self, "quaff_seen", (0, 0))[0] < 3:
            n, v = 1, self.quaff_seen[1] - 1    # the line came in a chunk of its own
        if n:
            # "Your stomach is nearing its capacity.": over 43 with this one
            # down, without it 43 at most. One that comes before our count
            # says so shows the count ran low: a point more
            v = min(THIRST_CAP, max(v + n, 44) if v + n >= 43.5 else 45) if near \
                else min(v + n, 43)
        elif near:
            v = max(v, 44)
        if re.search(r"^(?:<[^>]*>\s*)*You are full\.", text, re.M):
            self.state["food_full"] = time.time()
            self.state.setdefault("food_since", time.time())
        if n:
            self.state.pop("food_full", None)       # one went down: not at the brim
            self.state.pop("food_since", None)
        if "stomach cannot contain any more" in text:
            self.stomach_refused = time.time()
            # thirst only gets to 48 past "nearing its capacity" or a fountain,
            # and we see both: a refusal our count can't explain is the meal.
            # Ten minutes of them with no potion down between, and the count
            # is wrong. (Three in a row was the first rule: the hunger point
            # that clears it comes on half the ticks, six carrots at 00:16 on
            # 12-26 drew three refusals in four minutes, and thirst was put
            # at 48 with the true count near 32)
            since = self.state.setdefault("food_since", time.time())
            if v < 46.5 and time.time() - since < 600:
                self.state["food_full"] = time.time()
            else:
                v = max(v, THIRST_CAP)
        self.state["thirst"] = [float(v), time.time()]

    def round_live(self, r):
        """A config round runs at our level ("since_level" to "until_level")."""
        return r.get("since_level", 0) <= self.level <= r.get("until_level", 10 ** 6)

    def in_hand(self, pat):
        """How many carried items match pat, the bag not counted: what a fight
        can use without a `get`."""
        inv, n = getattr(self, "inv", []), getattr(self, "inv_n", {})
        return sum(n.get(i, inv.count(i)) for i in set(inv) if re.search(pat, i, re.I))

    def kept_out(self, item):
        """Never bagged: what a live round needs in hand (its healing potions)."""
        return any(re.search(pat, item, re.I) for r in self.cfg.get("rounds", [])
                   if self.round_live(r) for pat, _ in r.get("need", []))

    def round_short(self):
        """A live round is short of what it needs to start: shop now."""
        for r in self.cfg.get("rounds", []):
            if not self.round_live(r):
                continue
            if any(self.have(pat) < n for pat, n in r.get("need", [])) \
                    or (r.get("recite") and self.have(r["recite"]) < 1):
                return True
            # "potion_heal": the spare ones are the sleep we skip; out of them,
            # shop (a dozen last two fights)
            ph = r.get("potion_heal")
            if ph and self.in_hand(ph) <= max([n for q, n in r.get("need", []) if q == ph] or [0]):
                return True
        return False

    def round_ready(self, r):
        """May this round set out (hp aside)? Its "need" items in hand, a
        scroll for "recite", and no flee from it lately: after one, none for
        "flee_pause" seconds; after two at one level, none until the next."""
        name = r["name"]
        fl = self.state.get("round_flees", {}).get(name)
        if fl and (time.time() - fl.get("t", 0) < r.get("flee_pause", 6 * 3600)
                   or (fl.get("n", 0) >= 2 and fl.get("level") == self.level)):
            return False
        why = None
        if r.get("recite") and self.have(r["recite"]) < 1:
            why = "no scroll for '%s'" % r["recite"]
        # gear about to break (armour is scrapped at 0): the shield's block is
        # the first of the three rolls that stop his swings
        worn_out = [n for l, c, n in getattr(self, "worn_cond", []) if REPAIR_BAD.search(c)]
        if r.get("attack") and worn_out:
            why = "%s needs the blacksmith" % ", ".join(worn_out)
        if self.round_held(r):
            why = "x%d on the kill list: clearing it first" % self.round_count(r)
        if self.round_full(r):
            why = "the stomach takes %d more potions, %d wanted" % (
                self.potion_room(), r.get("potion_room", POTION_ROOM))
        for pat, n in r.get("need", []):
            if self.in_hand(pat) < n:
                why = "%d of %d '%s' in hand" % (self.in_hand(pat), n, pat)
        if why:
            said = self.__dict__.setdefault("round_said", {})
            if time.time() - said.get(name, 0) > 900:
                said[name] = time.time()
                log.info("round %s: not setting out: %s", name, why)
            return False
        return True

    def round_full(self, r):
        """An attack round that heals by potion ("potion_heal") waits until
        "potion_room" of them fit: full, the fight has none."""
        return bool(r.get("attack") and r.get("potion_heal")
                    and self.potion_room() < r.get("potion_room", POTION_ROOM))

    def round_count(self, r):
        """How often the round's mob stands on our kill list (0: off it)."""
        name = (r.get("mob") or "").lower() \
            or self.state["mob_stats"].get(r.get("line") or "", {}).get("name")
        return next((e[1] for e in self.state.get("killtrack", []) if e[0] == name), 0)

    def round_held(self, r=None):
        """A live round waits for its mob to drop off the kill list: from
        "hold_at" kills it pays 55% or less (22% from the 11th), and with every
        gap between fights slept away nothing new went on the list: the ninja
        leader stood at x10 after 2 h 15 min on 12-25. Held for "hold_max"
        seconds at most (the sweep may run out of kinds), then fought anyway."""
        for r in ([r] if r else self.cfg.get("rounds", [])):
            if not self.round_live(r) or not r.get("hold_at"):
                continue
            holds = self.state.setdefault("round_hold", {})
            if self.round_count(r) < r["hold_at"]:
                if holds.pop(r["name"], None):
                    log.info("round %s: off the kill list again (x%d)", r["name"], self.round_count(r))
                continue
            t0 = holds.setdefault(r["name"], time.time())
            if time.time() - t0 < r.get("hold_max", 2700):
                return True
        return False

    def round_heal(self):
        """Spare healing potions instead of sleep, for a live round with
        "potion_heal" (a pattern): 33 hp a minute asleep made a third of our hp
        nine minutes, and the camp-out left no time for the kill list. Potions
        over the round's own "need" are drunk, one a call, until hp reaches
        its min_hp. True if one was drunk."""
        if self.fighting or not self.state.get("stay_start") \
                or time.time() < getattr(self, "quaff_full_until", 0):
            return False
        for r in self.cfg.get("rounds", []):
            pat = r.get("potion_heal")
            if not pat or not self.round_live(r) or self.round_held(r):
                continue
            # all but "potion_keep" (2) may go: the round's "need" (6) is
            # for the fight, round_ready asks for it again before setting out,
            # and a round short of it shops at once. Kept back whole, a fight
            # that began with 6 in hand left none to drink (16:56, 17:35)
            keep = min(max([n for q, n in r.get("need", []) if q == pat] or [0]),
                       r.get("potion_keep", 2))
            if r.get("attack"):
                self.warm_up()      # hp is judged against the max the fight has
            if self.hp >= r.get("min_hp", 0.85) * self.maxhp or self.in_hand(pat) <= keep \
                    or self.maxhp - self.hp < 80:
                continue
            # the fight's own potions come first: drink here only what leaves
            # "potion_room" of them fitting (stomach_scan)
            # (on thirst alone: after a meal eaten to "full" a try every
            # 75 s finds out when they go down again)
            if self.thirst_room() <= r.get("potion_room", POTION_ROOM):
                continue
            fl = self.state.get("round_flees", {}).get(r["name"])
            if fl and time.time() - fl.get("t", 0) < r.get("flee_pause", 6 * 3600):
                continue
            item = next((i for i in getattr(self, "inv", []) if re.search(pat, i, re.I)), None)
            if not item:
                continue
            hp0 = self.hp
            self.quaffing = True
            try:
                t = self.use_item("quaff", item) or ""
            finally:
                self.quaffing = False
            if "you quaff" not in t.lower():
                # "Your stomach cannot contain any more.": out of a fight a
                # potion is a drink, and the bot keeps itself watered. One fits
                # about every tick (12-25: five tries in 2 s were all refused
                # and each was counted as drunk). Try again in a tick
                self.quaff_full_until = time.time() + 75
                if "stomach" not in t.lower():
                    log.info("round %s: quaff %s: %s", r["name"], item,
                             PROMPT_RE.sub("", t).strip().split("\n")[0][:80])
                return False
            self.used_one("^" + re.escape(item) + "$")
            self.cmd("")
            log.info("round %s: quaffed %s, hp %d -> %d/%d (%d in hand)", r["name"], item, hp0,
                     self.hp, self.maxhp, self.in_hand(pat))
            return True
        return False

    def round_recite(self, r):
        """Read the round's scroll ("recite": a pattern; detect invisibility
        for a mob that `kill` can't otherwise target) unless one was read
        within "recite_span" seconds. False if there is none to read."""
        pat = r.get("recite")
        if not pat:
            return True
        last = self.__dict__.setdefault("round_recited", {})
        if time.time() - last.get(r["name"], 0) < r.get("recite_span", 100):
            return True
        item = self.fetch(pat)
        if not item and not self.fighting:
            # lights burn out in 20-30 minutes, the stage is dark, and "look in
            # bag" then says only "It is pitch black": no scroll found, and the
            # visit was put off two minutes (16:03 and 16:39 on 12-25). Light
            # one from the bag and look again
            here = self.room
            self.worn_count()
            if self.light_trip() and self.room == here and not self.fighting:
                item = self.fetch(pat)
        if not item or self.fighting:
            return False
        kw = self.state.get("item_kw", {}).get(item, self.item_kw(item))
        ok = False
        for _ in range(4):      # a reading can fail ("You failed."): up to three more
            t = self.cmd(f"recite {kw}")
            self.used_one(pat)
            ok = "you recite" in t.lower() and "you failed" not in t.lower()
            log.info("round %s: recite %s: %s", r["name"], item,
                     " / ".join(l.strip() for l in PROMPT_RE.sub("", t).splitlines() if l.strip())[:120])
            if ok or "you recite" not in t.lower() or self.fighting or not self.fetch(pat):
                break
        if ok:
            last[r["name"]] = time.time()
        return ok

    def round_scale(self, name):
        """What a round's mob pays at our level against its capped pay (fight.c
        xp_compute: victim level - ours + 10 tenths of its worth, 13 at most).
        The foreman (config "level" 69) pays the cap to L66, then 12/13 at L67,
        11/13 at L68: the best seen is no measure of a fresh kill up there."""
        for r in self.cfg.get("rounds", []):
            if r.get("kw") and r["kw"] in (name or "") and r.get("level"):
                return max(0, min(13, r["level"] - self.level + 10)) / 13
        return 1.0

    def round_under_way(self):
        """Walking to a config round's room (round_trip has the walk): errands
        wait. Only while the round would go on: it gives up after 12 walks."""
        going = getattr(self, "round_walks", None)
        if not going or not self.state.get("stay_start") or self.map.fence is None \
                or self.favor_low():
            return False
        seen = self.state.get("rounds", {})
        return any(going.get(r["name"]) and self.round_live(r)
                   and time.time() - seen.get(r["name"], 0) >= r.get("every", 900)
                   for r in self.cfg.get("rounds", []))

    def round_due(self):
        """A config round is due and round_trip would set out: the hp it starts
        at and a scroll of return in hand."""
        st = self.state
        if not st.get("stay_start") or self.map.fence is None or self.favor_low():
            return False
        return any(self.round_live(r)
                   and time.time() - st.get("rounds", {}).get(r["name"], 0) >= r.get("every", 900)
                   and self.hp >= r.get("min_hp", 0.85) * self.maxhp
                   for r in self.cfg.get("rounds", [])) and self.have(WANTS[1][1]) >= 1

    def round_pending(self, strength=0):
        """A config round would be held up by a filler fight now: one is due
        inside FILLER_LEAD, or (for a kind rated stronger than us) the fight
        would leave us under the hp the round starts at."""
        st = self.state
        if not st.get("stay_start") or self.map.fence is None or self.favor_low():
            return False
        for r in self.cfg.get("rounds", []):
            if not self.round_live(r) or self.round_held(r):
                continue    # (held for its kill-list count: fillers are the point)
            if strength > 0 and self.hp < (r.get("min_hp", 0.6) + FILLER_HP) * self.maxhp:
                return True
            if r.get("every", 900) - (time.time() - st.get("rounds", {}).get(r["name"], 0)) < FILLER_LEAD:
                return True
        return False

    def worn_lines(self):
        """This stay's earners by room line: (line, kills, best pay)."""
        st = self.state
        start = st.get("stay_start")
        if not start:
            return []
        since = max(start, time.time() - WORN_SPAN)
        listed = {e[0] for e in st.get("killtrack", [])}
        return [(l, e[0], e[1]) for l, e in st.get("linekills", {}).items()
                if e[2] >= since and e[1] >= BRAVE_PAID_XP and self.lk_name(l) in listed]

    def stay_worn(self, under=WORN_PAY):
        """The stay's earners would pay under WORN_PAY of their fresh worth on
        the next kill, weighted by what each paid at its best."""
        lines = self.worn_lines()
        fresh = sum(best for _, _, best in lines)
        return fresh > 0 and sum(best * cap_mult(n) for _, n, best in lines) < under * fresh

    def filler_line(self, line):
        """A kind worth killing only to move the kill list on: off the list, pays
        nothing, beaten often (20 wins to each flee or death: the elephant, the
        student and the tower clerk each carry one old death among 50-90 wins,
        and with those ruled out the first sweep ran dry two kinds short) and
        rated no stronger than us."""
        st = self.state["mob_stats"].get(line, {})
        info = self.state["mob_lines"].get(line) or {}
        name = st.get("name")
        return bool(name) and st.get("noxp") and st.get("wins", 0) >= 5 \
            and (st.get("flees", 0) + st.get("deaths", 0)) * 20 <= st.get("wins", 0) \
            and info.get("str") is not None and info["str"] <= 0 \
            and not any(e[0] == name for e in self.state.get("killtrack", [])) \
            and self.prey_ok(line)

    def worn_report(self):
        return ", ".join("%s x%d (%d%%)" % (l[:28], n, round(100 * cap_mult(n)))
                         for l, n, _ in self.worn_lines())

    def mob_name(self, line):
        """The short name a room line's mob dies as, if known: learnt from the
        kill, else a tracked name the line starts with."""
        st = self.state["mob_stats"].get(line, {})
        if st.get("name"):
            return st["name"]
        low = line.lower()
        names = [e[0] for e in self.state.get("killtrack", [])
                 if low.startswith(e[0]) and (len(low) == len(e[0]) or not low[len(e[0])].isalnum())]
        return max(names, key=len) if names else None

    def kill_times(self, line):
        name = self.mob_name(line)
        return next((e[1] for e in self.state.get("killtrack", []) if e[0] == name), 0) if name else 0

    def rotation_wanted(self, n=CAPPED_KILLS):
        """A mob that paid well is (nearly) capped: other kinds are worth killing
        just to push it off the list."""
        # from the 11th kill a kind pays (20-n)/20 halved: a quarter or less
        # (fight.c xp_compute; damage xp too, via timeskilled)
        return any(e[1] >= n and self.earner(e[0]) for e in self.state.get("killtrack", []))

    def earner(self, name):
        """A kind whose fight paid BRAVE_PAID_XP+ in the last EARNER_SPAN. best_xp
        is a lifetime best: the small drow's 27k from L30 made its 0-xp kills
        (x9) look like a capped earner and ended the 12-05 11:16 stay after three
        boar fights. Kinds with no earned_at yet (recorded from 12-04) fall back
        to best_xp only while they have no 0-xp mark at our level."""
        t = self.state.get("earned_at", {}).get(name)
        if t is not None:
            return time.time() - t < EARNER_SPAN
        if self.state.setdefault("best_xp", {}).get(name, 0) < 3000:
            return False
        return not any(st.get("name") == name and st.get("noxp", 0) >= self.level
                       for st in self.state["mob_stats"].values())

    def stay_earner_listed(self):
        """On a mainland stay, a kind that paid BRAVE_PAID_XP+ this stay is on the
        kill list: each new kind killed now pushes it a place nearer the end, so
        the 0-xp kinds are worth killing during the respawn waits rather than
        all after the cap. On 12-04 the rotation from 21:56 (tower folk, two
        healer rests after the Matriach and the drow, then home) took 33 min."""
        start = self.state.get("stay_start")
        if not start or self.map.fence is None:
            return False
        earned = self.state.get("earned_at", {})
        return any(earned.get(e[0], 0) >= start for e in self.state.get("killtrack", []))

    def capped_far(self):
        """An earner at CAPPED_KILLS that mainland kills won't push off the list
        soon. The list is first in, first out (handler.c add_kill): a kind drops
        off after killtrack_size() new kinds, however often it is killed again.
        On 12-03 (19:26-21:50) mainland kinds pushed the boar off at x11 with no
        trip home; ~1 new kind per 6 min there, so a kind within ROTATE_NEAR
        places of the end is left to fall off (the 25-min trip home costs more).
        From HARD_CAP kills, go home anyway."""
        kt = self.state.get("killtrack", [])
        size = self.killtrack_size()
        return any(self.earner(e[0]) and (
            e[1] >= HARD_CAP or (e[1] >= CAPPED_KILLS and size - i > ROTATE_NEAR))
            for i, e in enumerate(kt))

    def pays_nothing(self, line):
        """Treat this mob as paying no experience (now)?"""
        if self.kill_times(line) >= 16:
            return True     # (nearly) capped: 1/12 or less, then 0 from the 20th
        # rotating at home: a kind already on the list doesn't push the capped
        # earner off it, and home kinds pay ~0. Orc thieves x11 and rats for two
        # hours on 12-02 moved the boar from 10th to 17th of 20
        if self.map.fence is None and self.kill_times(line) > 0 and self.rotation_wanted() \
                and self.state.get("best_xp", {}).get(self.mob_name(line) or "", 0) < BRAVE_PAID_XP:
            return True
        st = self.state["mob_stats"].get(line, {})
        if self.level < st.get("noxp", 99):
            return False
        # marked before the tracker was understood: may have been capped, not
        # too low. One more kill (while not in the list) tells
        if not st.get("noxp_checked") and self.kill_times(line) == 0:
            return False
        # another kind killed pushes a capped money-maker down the list
        name = self.mob_name(line)
        if (self.rotation_wanted() or self.stay_earner_listed()) and not (name and any(
                e[0] == name for e in self.state.get("killtrack", []))):
            return False
        return True

    def rebuild_killtrack(self):
        """No list yet: replay every kill in the session log (the game keeps its
        list in the pfile, across logins)."""
        if "killtrack" in self.state:
            return
        self.state["killtrack"] = []
        best = self.state.setdefault("best_xp", {})
        last = None
        try:
            with open(os.path.join(LOG_DIR, "session.log"), errors="replace") as f:
                for l in f:
                    if "is DEAD!!" in l and "KILLED" not in l:
                        m = re.match(r"^(?:<[^>]*>\s*)*(.+?) is DEAD!!", l.strip())
                        if m:
                            self.track_kill(m.group(1))
                            last = m.group(1).strip().lower()
                    elif last and "experience points" in l:
                        m = re.search(r"You receive (\d+) experience", l)
                        if m:
                            best[last] = max(best.get(last, 0), int(m.group(1)))
                        last = None
        except OSError:
            pass
        log.info("kill tracker rebuilt from the session log: %s",
                 ", ".join(f"{n} x{c}" for n, c in self.state["killtrack"]))

    def note_kills(self, n):
        """Count kills toward un-wearing the areas we're not in."""
        here = self.map.rooms.get(self.room, {}).get("area") if self.room else None
        worn = self.state.setdefault("worn_areas", {})
        for area in list(worn):
            if area != here:
                worn[area] += n
                if worn[area] >= 50:
                    del worn[area]
                    log.info("%s should give experience again", area)

    def strong_bystander(self, rid):
        """A mob in the room far tougher than us: it may join the fight. Two
        "extremely experienced" skeletons sitting by a mischievous rat in the
        lower sewers took us from 207 to 27 hp in one round (L16 death)."""
        things = self.map.rooms.get(rid, {}).get("things", [])
        mobs = [l for l in things if (self.state["mob_lines"].get(l) or {}).get("kw")
                and "corpse" not in l.lower()]
        if len(mobs) >= 5:
            # a crowd joins in: 4 goblin warriors and Ned Shankshaft piled on
            # when we attacked a giant ant in #5139, taking us from 229 to 0 hp
            return True
        for line in things:
            info = self.state["mob_lines"].get(line)
            if not info or not info.get("kw") or info.get("con") is None or not info.get("lvl"):
                continue
            if HARMLESS_BYSTANDER.search(line):
                continue
            if self.align_hunting() and (self.align_pull(line) or 0) < 0:
                continue    # the good prey itself (its record carries the lady's flees)
            st = self.state["mob_stats"].get(line, {})
            if st.get("wins", 0) >= 5 and not st.get("deaths") \
                    and st.get("flees", 0) * 5 <= st.get("wins", 0):
                continue    # beaten often: a giant ant (77 wins) rated 6 shut every ant room
            need = kill_level(info, st)
            # a strong rating from more than 10 levels ago is stale (prey_ok
            # won't fight on it): it mustn't keep the recheck trip away too.
            # Mistwood's citizens, rated 9 at L19, shut every Mistwood room
            if info["lvl"] < self.level - 10 and info["con"] >= 0:
                continue
            if (need is not None and need >= self.level + 3) \
                    or (info["con"] >= 6 and info["lvl"] < self.level):
                return True
        return False

    def attackable(self, line):
        if NEVER_ATTACK.search(line) or AFFECT_LINE.search(line):
            return None
        # speech is not a mob in the room: at 04:07 on 12-17 'a seamstress girl
        # says, "Excuse me, ..."' in Elaevyan (spec_guard town guards) drew 16
        # "kill seamstress" in 30 s after she had walked off
        if SPEECH_LINE.search(line):
            return None
        # worn-out areas still pay favor for sacrifices: fight there only to
        # rebuild favor (farm_favor walked us there); peaceful areas never
        area = self.map.rooms[self.room].get("area")
        town = self.town_open(self.room)
        if self.peaceful(area) and not (town and GOOD_HINT.search(line)):
            return None
        if self.worn_out(self.room) and not self.need_favor() and not town:
            return None
        low = line.lower()
        if any(p in low for p in self.players):
            return None
        r = self.map.rooms[self.room]
        if r["safe"] or r["danger_level"] >= self.level:  # just passing through
            return None
        kw = self.mob_keyword(line)
        if not kw:
            return None
        info = self.state["mob_lines"][line]
        if info.get("lvl") != self.level and not self.hallucinating():
            # ratings are relative to our level; re-check after levelling. Not
            # while hallucinating: garbled replies scored 6 (unrecognised) and
            # made giant ants beaten 77 times look unbeatable at L23
            t = self.cmd(f"consider {kw}")
            self.con_parts = (None, None)
            con = self.score_consider(t, line) if "not here" not in t.lower() else None
            if con is not None:
                info["con"] = con
                info["lvl"] = self.level
                info["exp"], info["str"] = self.con_parts
        return kw if self.prey_ok(line) else None

    def gear_mob(self, line):
        """Does this room line show a mob that drops gear we're grinding for?"""
        low = line.lower()
        return any(is_mob_line(m, low) for m in
                   getattr(self, "armour_mobs", set()) | getattr(self, "weapon_mobs", set()))

    def victim_align(self, line):
        """The mob's own alignment, estimated from its kills. DoD moves ours
        toward the victim's: change ~ (victim - ours) / div, div 4 while |ours|
        <= 350, else 20 (lizardmen: -51 at 207, -29 at 116, -18 at 75 -> ~3;
        wraiths: +139 at 57, +143 at 73 -> ~620; a little boy: -50 at 1000 ->
        ~0). The median of the estimates, so one misattributed kill doesn't
        flip it: a +87 at 117 (another mob dying in the same fight) made every
        lizardman look like it raised alignment, and with alignment at 211 it
        skipped them all for two hours on 11-18 (0 kills)."""
        st = self.state["mob_stats"].get(line, {})
        hist = st.get("align_hist") or (
            [[st.get("align_at", 1000), st["align"]]] if "align" in st else [])
        vs = sorted(at + (20 if abs(at) > 350 else 4) * d for at, d in hist
                    if -1000 < at + d < 1000)   # clipped at a cap says little
        return vs[len(vs) // 2] if vs else None

    def align_pull(self, line):
        v = self.victim_align(line)
        if v is not None:
            cur = self.state.get("alignment", 0)
            step = (v - cur) / (20 if abs(cur) > 350 else 4)
            return -1 if step <= -1 else 1 if step >= 1 else 0
        return self.align_pull_old(line)

    def align_pull_old(self, line):
        """Will killing this mob lower our alignment from where it is now? -1 yes,
        +1 no (raises it, or leaves it at the cap), None unknown. SMAUG lowers it
        when the victim's alignment is at least (ours - 500), so a mob that lowered
        it at A lowers it at any alignment below A, and one that raised it at B
        raises it at any alignment above B. Judged from all its kills: Knat's
        citizens lowered it at 816 and once read +1 at 776, and keeping only the
        last kill dropped them for good (11-12)."""
        st = self.state["mob_stats"].get(line, {})
        hist = st.get("align_hist") or (
            [[st.get("align_at", 1000), st["align"]]] if "align" in st else [])
        cur = self.state.get("alignment", 0)
        if any(d < 0 and at >= cur for at, d in hist):
            return -1
        if any(d > 0 and at <= cur for at, d in hist):
            return 1
        # a raise of d at B below the cap (SMAUG: B + (B - v - 500)/div) puts
        # the victim's alignment v at about B - 500 - div*d: it raises ours
        # while ours > v + 500 and lowers it once ours <= v + 500. The farm hand
        # (+5 at 603, +4 at 588: v ~ 0) got a new trial every few points (11-13)
        for at, d in hist:
            if d > 0 and at < 1000:
                div = 20 if abs(at) > 350 else 4
                if cur > at - div * d - div:
                    return 1
                if cur <= at - div * (d + 1) - div:
                    return -1
        return None

    def align_raise(self, line):
        """Expected alignment raise from killing this mob now, from the victim
        alignment its past raises imply (SMAUG: a victim v more than 500 below
        us raises ours by (ours - v - 500) / div, div 20 above |350|, else 4).
        None when no raise below the cap was measured."""
        cur = self.state.get("alignment", 0)
        v = self.victim_align(line)
        if v is not None:
            return max(0, int((v - cur) / (20 if abs(cur) > 350 else 4)))
        st = self.state["mob_stats"].get(line, {})
        best = None
        for at, d in st.get("align_hist") or []:
            if d > 0 and at < 1000:
                v = at - 500 - (20 if abs(at) > 350 else 4) * d
                r = max(0, cur - v - 500) // (20 if abs(cur) > 350 else 4)
                best = r if best is None else max(best, r)
        return best

    def prey_ok(self, line, recheck=False):
        """Would we attack the mob on this room line? Uses cached data only.
        recheck=True instead asks: was it rated at a lower level, so that it's
        worth going back to `consider` it again?"""
        if NEVER_ATTACK.search(line) or AFFECT_LINE.search(line) or "corpse" in line.lower() \
                or re.search(r"once a part of|once belonging to|^The (severed|sliced-off|torn-out|"
                             r"spilled|brains|whip-like)\b", line):   # body-part scraps
            return False
        info = self.state["mob_lines"].get(line)
        if not info or not info["kw"] or info.get("con") is None:
            return False
        stats = self.state["mob_stats"].get(line, {})
        if stats.get("never"):
            return False
        # config prey_lines: earners the consider rules would turn down. Willowland's
        # elite militiamen (L46, ~3,400-4,100 hp) rate "much less experienced but
        # much stronger", which reads as a padded low-level mob, and the unit
        # commander (L50) rates 2; on 12-17 only 0-xp weredogs were fought there
        pl = self.cfg.get("prey_lines")
        # ...but not one seen to pay 0 at this level: Ouranos' L50 dwarves pay
        # nothing from L60, and forced prey would have gone on dying for it, at
        # ~70 hp a fight the foreman rounds want. They fall to the rules below
        # (fillers while off the kill list)
        dry_now = stats.get("noxp_checked") and stats.get("noxp", 99) <= self.level
        if pl and not recheck and re.search(pl, line, re.I) and not SPEECH_LINE.search(line) \
                and "tells you" not in line and not stats.get("deaths") and not self.favor_low() \
                and not dry_now:
            return self.hp >= self.cfg.get("prey_lines_hp", 0.85) * self.maxhp \
                or "fighting YOU" in line
        # rated stronger than us more than 10 levels ago and never beaten: the
        # old rating says nothing now. Shadow Wood's quickwood (L39, ~5,600 hp)
        # and choke creeper (AC -112) were rated 8 at L19, which kill_level
        # reads as easy from L27. Consider it again first (recheck_trip)
        if not recheck and info.get("lvl", 0) < self.level - 10 and info["con"] >= 0 \
                and stats.get("wins", 0) < 3:
            return False
        # far below us yet with at least our hp ("very inexperienced but looks
        # about as strong as you": do_consider's "about as strong" is 1-300 hp
        # MORE than ours): a low-level mob built up with defences, paying
        # little for the risk. Dell's girl (dodge, parry, kicks: 3 flees, 421k
        # on 12-05), Delryn (shockshield: 614 -> 84 hp) and an apprentice magi
        # (spells: 603 -> 229) on 12-07, all unbeaten
        # ...unless the kind paid well within EARNER_SPAN (earner): an aggressive
        # mob starts its own fights, so wins (kept only for fights we pick) never
        # come. At L47 on 12-11 the Sands' desert trolls (L42, rated exp -3; best
        # kill 472k) fell to this rule, and the patrol said "nothing to hunt"
        if not recheck and stats.get("wins", 0) < 3 and "fighting YOU" not in line \
                and info.get("exp") is not None and info["exp"] <= -2 \
                and info.get("str") is not None and info["str"] >= 0 \
                and not self.earner(self.mob_name(line) or ""):
            return False
        # at most one flee per five wins, deaths never
        if self.favor_low() and "fighting YOU" not in line and (
                stats.get("deaths") or stats.get("flees", 0) * 5 > stats.get("wins", 0)):
            return False
        # a kind that pays nothing at our level is killed only to move the kill
        # list on: not when that would hold up a config round (FILLER_LEAD)
        # (favor and coin kills go on: rounds don't run with favor low)
        if not recheck and dry_now and "fighting YOU" not in line \
                and not self.need_favor() and not self.coin_short() \
                and self.round_pending(info.get("str") or 0):
            return False
        # config avoid_mobs: not worth fighting. Slime creatures paid ~4-5k a kill
        # but fled about once in six at ~25k a flee (11-14)
        if any(m.lower() in line.lower() for m in self.cfg.get("avoid_mobs", [])) \
                and "fighting YOU" not in line:
            return False
        # a Half-Troll's race is troubled by too good an alignment ("Your actions
        # have been incompatible with the ideals of your race", every tick at
        # 1000), and favor fell from loved to ignored in two hours while favor
        # hunting killed evil orcs for corpses: skip mobs that raise it
        troubled = time.time() - self.state.get("race_trouble", 0) < 900
        # how a kill moved alignment, if measured near where it is now (SMAUG:
        # at 1000 only mobs of 500+ lower it, 50 a kill; at 500 or less neutral
        # ones do too), else None: unknown, worth one kill to find out
        moved = self.align_pull(line)
        if not self.align_safe(line):
            return False
        beaten = stats.get("wins", 0) >= 3 and not stats.get("deaths") \
            and stats.get("flees", 0) * 5 <= stats.get("wins", 0)
        # at 1000, the cap, "raised" only means unchanged: fine for coins. Below it
        # they undo the good kills: orc thieves took 903 back to 1000 on 11-11
        # untried mobs only at the cap: below it (SMAUG) any victim more than 500
        # below us raises alignment. Ravens took 858 back to 944 on 11-11
        at_cap = self.state.get("alignment", 0) >= 1000
        coins = beaten and (self.saving_for_fare() or self.light_coins())
        # keep under the race's limit: the trouble last came at 261 and stopped
        # by 196 (11-13). Below 350 an evil victim raises it fast (an orc at 0:
        # +125), so from align_soft (150) up skip mobs known to raise it
        high = self.state.get("alignment", 0) >= self.cfg.get("align_soft", 150)
        # and skip one whose expected raise would cross align_max (220): two
        # wraiths in a row went 3 -> 128 -> 285 on 11-14, the second from below
        # align_soft, and the race trouble was back at once
        rise = self.align_raise(line)
        # unknown for this line: judge it by another line of the same mob. "a
        # long snake arrives from the west" was new at 233 on 11-19, attacked as
        # unknown, and took alignment to 416 (race trouble, mind ~-100), while
        # "a long snake arrives from the south" had shown it raises by ~140
        if moved is None:
            name = self.mob_name(line)
            if not name:
                low = line.lower()
                name = next((st.get("name") for st in self.state["mob_stats"].values()
                             if st.get("name") and low.startswith(st["name"])), None)
            if name:
                for other, st in self.state["mob_stats"].items():
                    if other != line and st.get("name") == name and st.get("align_hist"):
                        moved = self.align_pull(other)
                        r2 = self.align_raise(other)
                        rise = r2 if rise is None else rise
                        if moved is not None:
                            break
        # no extra margin: the rat ghost (87 -> 233) and wraiths (81 -> 226) land a
        # little over align_max, but the race trouble starts nearer 261, and a
        # margin would bar the wraiths, the upper sewers' best experience
        over = rise is not None and self.state.get("alignment", 0) + rise > self.cfg.get("align_max", 220)
        if (troubled or high or over) and (moved or 0) > 0 and not coins:
            return False
        # above align_soft an untried mob is a gamble a Half-Troll can't afford
        if high and moved is None and not at_cap and "fighting YOU" not in line and not coins:
            return False
        # a mob that pays no experience still pays favor when sacrificed, and
        # while troubled one that lowers alignment (sprites, -50) pays in that:
        # at devout[1000] on 11-09 the race message came every tick
        # nor does one that drops gear we're hunting: the gear grind walked past
        # a mysterious native (war spear) on 11-10 because it pays no experience
        # Fixing the alignment means killing good things (Gangien, 11-10): while
        # troubled, a no-experience mob whose pull is unknown gets one kill to learn it
        # and while saving for the voyage to good prey ("it can kill enough mobs to
        # get the 200 copper"), mobs beaten often pay in coins (orc thieves ~5 cp)
        if self.pays_nothing(line) and not self.need_favor() \
                and not (troubled and (moved < 0 if moved is not None
                                       else at_cap or bool(GOOD_HINT.search(line)))) \
                and not self.gear_mob(line) \
                and not coins \
                and not (beaten and self.coin_short()):
            return False
        # good prey's flees and deaths were the older lady's doing at #10552 (she
        # joins every fight): judged on them the boy needed L29 and was skipped
        # while standing beside it (11-12). Judge known-good prey by its wins
        if moved is not None and moved < 0 and self.align_hunting():
            need = kill_level(info, {"wins": stats.get("wins", 0)})
        else:
            need = kill_level(info, stats, brave=line in self.brave_lines() and not self.favor_low())
        if recheck:
            # not yet beatable, and only known from a lower level: `consider`
            # again for a sharper estimate. Rating 6 is unrecognised consider
            # text: shopkeepers and the like
            stale = info.get("lvl", 0) < self.level - 10 and info["con"] >= 0 \
                and stats.get("wins", 0) < 3
            return (need is None or need > self.level or stale) and info.get("lvl", 0) < self.level \
                and (info["con"] != 6 or not info.get("lvl")) \
                and time.time() - self.state.setdefault("rechecked", {}).get(line, 0) > 3600
        if need is None:
            return False
        if self.hp < 0.9 * self.maxhp and line in self.brave_lines():
            # brave-area mobs cost 100-200 hp a fight: fights started at 67-89%
            # cost 6 flees (~137k xp) in an hour on 11-14. Rest up first
            return False
        if self.hp < 0.8 * self.maxhp:
            need += 1   # hurt: only the clearly easy ones
        if self.state.get("hitroll", 99) < 5 or self.weapon_weak():
            # poorly geared: wins were earned with better gear. After losing the
            # war spear with its corpse (hitroll 15 -> -5) an ogre took it to 30 hp
            # and a carrion crawler, easy prey till then, to -1; with a weasel's
            # jaw (score 8.5 against the spear's 15+) crawlers and bats cost it
            # nine flees and 410k xp in an hour
            need += 2
        return self.level >= need

    def pick_target(self):
        if not self.room:
            return None
        for line in self.map.rooms[self.room]["things"]:
            if "fighting YOU" in line:
                return (line, self.mob_keyword(line) or "")
        if self.hp < 0.6 * self.maxhp:
            return None
        if self.strong_bystander(self.room):
            return None
        if self.guard_here():
            return None
        for line in self.map.rooms[self.room]["things"]:
            kw = self.attackable(line)
            if kw:
                return (line, kw)
        return None

    def guard_in(self, rid):
        """A guard stood in this room when we last looked, inside ten minutes:
        guard_here would refuse any fight there. On 12-19 a light grey wolf
        beside Ouranos' gate guard (#31009) counted as prey, was never fought,
        and drew the bot back from every look round the city: 154 walks to it
        in 40 minutes, awake at 463/710 mv between rounds."""
        if self.state.get("alignment", 0) >= 300:
            return False
        r = self.map.rooms.get(rid) or {}
        if time.time() - r.get("seen_at", 0) > 600:
            return False
        names = self.state.get("guard_names", [])
        return any(any(g in line for g in self.guard_lines) or any(n in line.lower() for n in names)
                   for line in r.get("things", []))

    def guard_here(self):
        """A spec_guard mob in the room: it would join any fight we start. At
        03:33 on 12-08 a peace keeper walked in on a fight with a young boy in
        Arun (#21188): dispel evil 175-260 a cast, a flee, and it followed and
        killed us (death 73, favor loved -> honored)."""
        if self.state.get("alignment", 0) >= 300:
            return False
        names = self.state.get("guard_names", [])
        for line in self.map.rooms[self.room]["things"]:
            low = line.lower()
            if any(g in line for g in self.guard_lines) or any(n in low for n in names):
                if getattr(self, "guard_logged", None) != self.room:
                    self.guard_logged = self.room
                    log.info("guard in #%s (%s): not starting a fight", self.room, line[:50])
                return True
        return False

    def fight(self, line, kw):
        if not kw and not self.fighting:
            # no keyword for it (it was gone when we tried): stale, forget it
            things = self.map.rooms[self.room]["things"]
            if line in things:
                things.remove(line)
            if "fighting YOU" in line:
                self.state["mob_lines"].pop(line, None)   # look it up afresh next time
            return
        # every fight we start, not only pick_target's: target and armour hunts
        # call fight() directly
        if not self.fighting and "fighting YOU" not in line and self.guard_here():
            return
        if not self.fighting:
            self.refresh_skills()
            self.warcry()
        log.info("attacking '%s' (%s) hp %d/%d", kw, line[:60], self.hp, self.maxhp)
        self.last_fight = (line, time.time())
        self.last_xp = None
        self.last_dead_name = None
        t = self.cmd(f"kill {kw}")
        if "in your dreams" in t.lower():
            # asleep: it typed "kill field" 574 times at #4591 on 11-11, starving
            self.cmd("wake")
            self.cmd("stand")
            t = self.cmd(f"kill {kw}")
        low = t.lower()
        # the game holds a command while an earlier one's wait runs (recite,
        # warmup, frenzy: seconds each), and cmd() gives up after 4 s, so the
        # answers can run a command or two behind: at 10:19 on 12-25 `kill
        # leader` read frenzy's reply, the fight began 2 s later, and the round
        # logged "nobody home" with the ninja leader swinging. Read on, up to
        # 6 s, until a fight shows or the kill's own answer does
        if not self.fighting and not KILL_ANSWER.search(low) and not REFUSE_RE.search(low):
            end = time.time() + 6
            while time.time() < end and not self.fighting and not KILL_ANSWER.search(low):
                low += self.read(timeout=1.0).lower()
        if not self.fighting:
            if any(s in low for s in ("can't do that here", "magical force",
                                      "not in a safe", "a powerful force", "peaceful")):
                self.map.rooms[self.room]["safe"] = True
                return
            if "they aren't here" in low or "not here" in low or "kill whom" in low:
                # it wandered off; forget it until we see it again
                things = self.map.rooms[self.room]["things"]
                if line in things:
                    things.remove(line)
                return
            if "is dead!!" not in low:
                # usually it died or fled at once; only an explicit refusal counts
                if REFUSE_RE.search(low):
                    st = self.state["mob_stats"].setdefault(line, {})
                    st["refused"] = st.get("refused", 0) + 1
                    if st["refused"] >= 3:
                        st["never"] = True
                    log.info("can't attack %s: %s", kw, PROMPT_RE.sub("", t).strip()[:100])
                    return
                # the reply can come a prompt late: at 15:57 and 16:34 on 12-19
                # "kill cook" and "kill drunk" drew no answer in time, the grind
                # went on to "sleep" with the fight under way, and it was fought
                # from the rest loop with no room line (no win or 0-xp mark)
                for _ in range(2):
                    if self.fighting or "is dead!!" in low:
                        break
                    low += self.read(timeout=1.0).lower()
                if not self.fighting and "is dead!!" not in low:
                    return
        self.fight_loop(line)

    def fight_loop(self, line):
        start_hp = self.hp
        result = "win"
        end = time.time() + 180
        self.round_worst = 0
        failed_flees = 0
        add_phase = False
        fight_start = time.time()
        # two or more mobs on us in a first_areas area (the Sands' L42-46, 2,000-
        # 3,500 hp each) can't be won: leave at 60% with hp to get away on, the
        # scroll at once. At 20:41 on 12-14 two desert trolls met it at 825/880;
        # it finished one at 252 (finish-foe), and the other hunted it through
        # three flees to death 76 (favor loved -> honored, the Sands shut to L61)
        here0 = self.map.rooms.get(self.room) or {}
        cache = self.state.get("mob_lines", {})
        # ...counting bodies, not words: at 07:25 on 12-17 one Vahlkarian
        # militiaman's yell and emote lines made "2 mobs here" and it fled at once
        me = self.cfg.get("name", "").lower()
        bodies = [t for t in here0.get("things", [])
                  if ((cache.get(t) or {}).get("kw") or "fighting YOU" in t)
                  and not SPEECH_LINE.search(t) and "tells you" not in t
                  and not (me and me in t.lower())]
        crowd = here0.get("area") in self.cfg.get("first_areas", []) and len(bodies) >= 2
        if crowd:
            log.info("%d mobs here in %s: leaving at %d%% hp", len(bodies),
                here0.get("area"), 100 * self.cfg.get("crowd_flee_hp", 0.6))
        while self.fighting and time.time() < end:
            frac = self.hp / self.maxhp
            # a group of ogres hit for 42 a round: by 40% hp two more such rounds
            # killed us, flee attempts failing. Flee while 2-3 of the worst rounds
            # seen this fight would still leave us standing
            worst = self.round_worst
            potion = next((i for i in getattr(self, "inv", []) if POTION_ITEM.search(i)
                           and not re.search(CURE_POISON, i, re.I)), None)
            # in a good-prey room, whatever joins in (#10552's older lady, ~90 a
            # round) is a defender, not prey. Finish the child (2-3 rounds), then
            # leave at once: fighting her on took it from 267 hp to 126 and a
            # death, while fleeing at 75% left the boy alive (11-12)
            # ...but not in brave areas: lizardmen lower alignment, so the sewer
            # rooms are good-prey rooms too, and when a muck monster joined it
            # fled at 204/398 the moment the lizardman died (63k xp, 11-20).
            # There the newcomer is judged by its own blows (add_phase below)
            here_area = (self.map.rooms.get(self.room) or {}).get("area") or ""
            defender = self.align_hunting() and self.room in self.state.get("good_rooms", {}) \
                and here_area not in self.brave_areas()
            # ...only in a fight we chose (line): at 22:57 on 12-17 three ravens
            # jumped it outside the evil cabin (#2769, a stale good room), one
            # died to the first blow, and it fled at 912/979 (186k xp, favor)
            kid_dead = defender and bool(line) and getattr(self, "last_dead_at", 0) > fight_start
            # the foe we chose is dead and something that joined in fights on
            # (#9726 on 11-19: the drow died at 137/370 hp and it fled a small
            # drow that had landed nothing, losing 54k xp and favor). Judge the
            # newcomer by its own blows: its worst round starts again at 0, and
            # we stay while 3 of them leave us standing, down to a quarter hp
            dead_name = (getattr(self, "last_dead_name", "") or "").lower()
            if not add_phase and not defender and line and dead_name \
                    and getattr(self, "last_dead_at", 0) > fight_start \
                    and line.lower().startswith(dead_name):
                add_phase = True
                self.round_worst = 0
                worst = 0
                log.info("%s is dead; finishing what joined in at hp %d/%d",
                         dead_name, self.hp, self.maxhp)
            # a guard joined: leave at once, while there's hp to get away on
            guard_on = getattr(self, "guard_joined", 0) > fight_start
            # a flee_mob on us: leave at once with our hp, and read a scroll
            # home before it catches up (below)
            # ...only when it caught us hurt. At 16:18 on 12-11 the lamia met it
            # at 785/785, landed one 23-hp nick in three rounds, and the two
            # flees cost 372k (186,330 each). From 90% hp (config flee_mobs_hp)
            # it is fought under the normal flee rules; a Sands flee reads the
            # scroll at once, so it can't chain any more
            hunter_on = getattr(self, "hunter_at", 0) > fight_start - 5 \
                and (self.cfg.get("flee_mobs_hp", 0.9) >= 1
                     or start_hp < self.cfg.get("flee_mobs_hp", 0.9) * self.maxhp)
            # (>= 1 means always: warmup lifts hp over the max shown, and at 17:00
            # on 12-15 the lamia met it at 871/841, so 1.01 x max let it fight;
            # a desert troll joined at 330 and the flee came at 154/835)
            if getattr(self, "hunter_at", 0) > fight_start - 5 and not hunter_on \
                    and not getattr(self, "hunter_logged", 0) > fight_start - 5:
                self.hunter_logged = time.time()
                log.info("a flee_mob is on us at hp %d/%d (fight began at %d): fighting it",
                         self.hp, self.maxhp, start_hp)
            hitters = {n for n, t in getattr(self, "hit_by", {}).items()
                       if t > max(fight_start, time.time() - 8)}
            crowd_now = len(hitters) >= 2 and here_area in self.cfg.get("first_areas", [])
            if crowd_now and not crowd and not getattr(self, "crowd_logged", 0) > fight_start:
                self.crowd_logged = time.time()
                log.info("%s on us at hp %d/%d: a crowd now, leaving at %d%% hp",
                         " and ".join(sorted(hitters)), self.hp, self.maxhp,
                         100 * self.cfg.get("crowd_flee_hp", 0.6))
            guard_on = guard_on or hunter_on \
                or ((crowd or crowd_now) and frac < self.cfg.get("crowd_flee_hp", 0.6))
            # a flee costs 186,330 xp at L46: a Sands kill, or six tunnel fights.
            # 12-11 14:04: it fled a giant cave rat (worst round ~56) at 324/841,
            # 38%, then again from the rat that followed. With the foe's worst
            # round under a quarter of our hp, stay to 30%. In a first_areas
            # roam (the Sands) 2x the worst round, not 2.5x: at 13:24 a yellow
            # dragon's opening breath (241) made it flee at 572/841, and the
            # dragon followed and was killed from 572 to 439 anyway
            roam = here_area in self.cfg.get("first_areas", [])
            flee_frac = 1.01 if kid_dead or guard_on else \
                0.30 if defender else 0.25 if add_phase else \
                0.30 if worst and self.hp > 4 * worst else 0.40
            worst_mult = 2.0 if defender else 3.0 if add_phase else 2.0 if roam else 2.5
            # ...but leaving comes first: at 22:35 on 12-16 a troll and a greater
            # hatori (~120 a round) had it at 391/852, it tried a vial ("knocked
            # from your hand"), and fled a round later at 296
            # ...and not into a full stomach: refused, it is no potion at all,
            # and trying each round kept the flee rules below from ever being
            # read. After a refusal, one try a minute (a tick may have made room)
            refused = getattr(self, "stomach_refused", 0)
            if (frac < 0.45 or self.hp <= 3 * worst) and potion \
                    and (self.potion_room() > 0 or time.time() - refused > 60) \
                    and not (guard_on and self.hp > 1.5 * worst):
                self.quaffing = True
                try:
                    self.use_item("quaff", potion)
                finally:
                    self.quaffing = False
                if getattr(self, "stomach_refused", 0) > refused:
                    log.info("potion refused, the stomach is full: hp %d/%d, foe %s", self.hp,
                             self.maxhp, getattr(self, "foe_cond", "?"))
                else:
                    # one off the stack: remove() took the whole kind out of self.inv,
                    # so a second potion of the same name was never drunk in that fight
                    self.used_one("^" + re.escape(potion) + "$")
            elif (frac < flee_frac or self.hp <= worst_mult * worst) and (guard_on or not (
                    (failed_flees or (not defender and self.hp > (2.5 if roam else 1.5) * worst
                                      and self.hp > (0.25 if roam else 0.15) * self.maxhp))
                    and FOE_NEARLY_DEAD.search(getattr(self, "foe_cond", "")))):
                # fleeing costs favor as well as experience ("fleeing decreases
                # favor", Gangien 11-14: liked to hated in a day of sewer
                # wraiths), so a foe "covered in blood" or worse is finished
                # while another of its worst rounds leaves us standing
                # each failed flee costs xp (12.6k at L21). Blinded by an orc
                # captain's gouge, 12 attempts in a row failed (~150k lost)
                # while the captain was already 'almost dead': once a flee has
                # failed, finish off a nearly dead foe instead of paying again
                fled_from = self.room
                # wait for the outcome line: the round's prompt can come first,
                # and at 00:08 on 12-12 that read as no flee, so the scroll never
                # came and the lamia caught it again (fight.c do_flee messages)
                t = self.cmd("flee", timeout=4, expect=FLEE_EXPECT)
                if "attempt to flee" in t.lower() and "you flee" not in t.lower():
                    failed_flees += 1
                if "you flee" in t.lower() or "Exits:" in t:
                    result = "flee"
                    self.state["last_flee"] = time.time()
                    self.last_attacked = time.time()
                    if not line:
                        log.info("fled from an attacker in #%s, hp %d/%d",
                                 fled_from, self.hp, self.maxhp)
                    # a mob we chose to fight is ruled out by its own record;
                    # the room is quarantined only for one that attacked us
                    # ...but not a good-prey room while lowering alignment: the
                    # traveling merchant at #10552 shut the children off after one
                    # flee ("go for it anyways", Gangien 11-10)
                    towns = self.cfg.get("align_towns", ["Town of Knat"])
                    farea = (self.map.rooms.get(fled_from) or {}).get("area") or ""
                    # good-prey rooms and the alignment towns (Knat): shut only
                    # for 30 minutes. A flee at #80000 on 11-12 shut Knat's
                    # citizens off until L24, just when they were needed
                    good = bool(fled_from) and ((self.align_hunting() and (
                        fled_from in self.state.get("good_rooms", {})
                        or any(t.lower() in farea.lower() for t in towns)))
                        or farea in self.brave_areas())   # brave areas: 30 minutes too
                    # a good-prey room is shut after any flee, chosen fight or not:
                    # fleeing the girl's fight to #10551 it walked straight back
                    # in, and the lady and merchant took it to 2 hp (11-12)
                    # shut before and fled again once it reopened: one level of
                    # slack isn't enough. The cave fisher in the Tunnels under
                    # Orborlon: two flees at L25 shut #1006/#1008 to L26, a third
                    # at #1001 on reaching L27 (11-20)
                    # (a quarantine from this same fight doesn't count: the
                    # boar at #21071 took two flees in 4 s on 11-20)
                    # ...a shut that ran out within the last REFLEE_LEVELS levels:
                    # #1058's old L25-30 cave fisher marks (danger 37) made the
                    # 12-07 22:29 hurt-walk flee at L41 shut 25 tunnel rooms to L46,
                    # the trapper, cave fisher and behir among them
                    reflee = bool(fled_from) and not good and \
                        (self.map.rooms.get(fled_from) or {}).get("danger_level", 0) \
                        >= max(1, self.level - REFLEE_LEVELS) \
                        and time.time() - getattr(self, "fresh_quarantine", {}).get(fled_from, 0) > 900
                    if fled_from and farea in self.cfg.get("first_areas", []):
                        # the Sands are rated 45, so every flee there was a "reflee":
                        # 12:14 and 13:24 on 12-11 shut 48 and 54 rooms to L50 and cut
                        # the Sands off. But shutting nothing let retreat() walk back
                        # into the brown dragon's #6383 three times with no scroll at
                        # 04:14 on 12-12 (death 75). Shut the room and its neighbours
                        # for 20 minutes only
                        self.timed_shut(fled_from, 1200)
                    elif hunter_on:
                        log.info("fled a hunter (config flee_mobs) in #%s: it roams, "
                                 "so no rooms are shut", fled_from)
                    elif fled_from and (self.mauled(15) or reflee) and not good:
                        # 40%+ of our hp in the opening rounds (Vanisias Vengeance's
                        # crew: 390->202 in 4 s, then two more flees, 11-20): a
                        # level of slack would reopen it next level
                        log.info("%s in #%s: shutting it for longer",
                                 "fled again" if reflee else "mauled", fled_from)
                        self.quarantine_near(fled_from, self.level + MAULED_SLACK - 2, depth=4)
                    elif fled_from and (not line or "fighting YOU" in line or good):
                        before = {rid: r["danger_level"] for rid, r in self.map.rooms.items()
                                  if r.get("area") == self.map.rooms[fled_from].get("area")} \
                            if good else None
                        self.quarantine_near(fled_from, self.level + FLEE_SLACK)
                        if good:
                            # a good-prey room: shut for 30 minutes so the retreat
                            # doesn't walk back in (it did, to -10 hp), then reopen
                            changed = {rid: lvl for rid, lvl in before.items()
                                       if self.map.rooms[rid]["danger_level"] != lvl}
                            self.state.setdefault("reopen", []).append(
                                {"at": time.time() + 1800, "rooms": changed})
                    # a pursuer is a second or two behind: read the scroll home
                    # as the very first command. On 12-11 the look, equipment,
                    # inventory and save after each flee let the lamia catch up 5
                    # times. Also for any flee under half hp on the mainland
                    scroll = next((i for i in getattr(self, "inv", [])
                                   if re.search(WANTS[1][1], i, re.I)), None)
                    if not scroll and any(re.search(WANTS[1][1], i, re.I)
                                          for i in getattr(self, "bag", [])):
                        # one command more, but a pursuer is seconds behind
                        if "You get" in self.cmd("get return bag", timeout=3):
                            scroll = "a scroll of return"
                    # never while fighting: "You recall from combat! You lose
                    # 648700 exps" or, half the time, "You failed! You lose 324350"
                    # (skills.c: 10% / 5% of the level), against a 194,610 flee. At
                    # 22:29 on 12-11 the flee landed in the lamia's room and the
                    # prompt already showed a foe; flee again (the loop) instead
                    if scroll and self.fighting:
                        log.info("fled into another fight at hp %d/%d: no scroll in combat",
                                 self.hp, self.maxhp)
                    if scroll and not self.fighting and (guard_on or (fled_from and farea in self.cfg.get("first_areas", []))
                                   or (self.hp < 0.5 * self.maxhp and fled_from
                                       and self.on_mainland(fled_from))):
                        kw = self.state.get("item_kw", {}).get(scroll, self.item_kw(scroll))
                        # one step further first. A hunter moves on the mobile pulse
                        # (4 s) and then waits 2 x PULSE_VIOLENCE (6 s; update.c), so
                        # the scroll raced its first step: lost at 21:27 and 00:08
                        # on 12-11/12 ("You recall from combat! You lose 648700").
                        # One room on, that first step finds the flee room empty, and
                        # if it catches us first we can't move and flee again (194k)
                        stepped = self.step_away(t, fled_from)
                        if self.fighting or stepped is None:
                            log.info("fled at hp %d/%d: caught before the step away; "
                                     "no scroll in combat", self.hp, self.maxhp)
                            self.room = None
                            # stay in this loop: the flee rules act next round.
                            # Breaking out at 03:08 on 12-12 ran the after-fight
                            # routine (equipment, inventory, compare, drop,
                            # sacrifice) while the brown dragon hit: 269 -> 212
                            continue
                        t2 = PROMPT_RE.sub("", self.cmd(f"recite {kw}", timeout=4)).strip()
                        log.info("fled at hp %d/%d%s: recited %s at once: %s", self.hp,
                                 self.maxhp, " from a hunter/guard" if guard_on else "",
                                 scroll, t2.replace("\n", " / ")[:100])
                        self.room = None
                        self.localize()
                        if "You recite" in t2 or "recall" in t2.lower():
                            if "You recite" in t2 and not self.fighting:
                                self.scroll_landed()
                            break
                    self.room = None
                    self.localize()
                    if guard_on and self.recite_return(
                            "fled a guard: it follows (death 73, Arun 12-08)"):
                        break
                    self.retreat()
                    break
            elif getattr(self, "disarmed", False):
                # a disarm drops the weapon at our feet: pick it up and wield it
                # again now (a rat in the sewers left us bare-handed for 5 hours)
                self.disarmed = False
                wname = self.weapon if self.weapon and not self.weapon.lower().startswith("something") \
                    else self.state.get("last_weapon")
                kw = self.item_kw(wname) if wname else "all"
                log.info("disarmed: picking up %s", wname or "what fell")
                g = self.cmd(f"get {kw}")
                if wname:
                    self.cmd(f"wield {kw}")
                if "You get" not in (g or ""):
                    self.disarm_kw = kw     # get it after the fight
            elif random.random() < 0.6 and (sk := self.combat_skill()):
                r = self.cmd(sk)
                uses = self.state.setdefault("skill_uses", {})
                uses[sk] = uses.get(sk, 0) + 1
            t = self.read(timeout=4)
            if not t:
                self.cmd("")
        # stunned and nothing died: the foe is still here and will go on hitting.
        # Count it as an attack, so the low-hp branch of the main loop retreats
        # rather than lying down beside it (#3141, 11-24: 53 hp -> 9)
        if result == "win" and time.time() - getattr(self, "stunned_at", 0) < 60 \
                and getattr(self, "last_dead_at", 0) < fight_start:
            log.info("stunned and the foe isn't dead: treating it as still after us (hp %d/%d)",
                     self.hp, self.maxhp)
            self.last_attacked = time.time()
        if result == "win" and getattr(self, "coins_left", False) and not self.fighting:
            # a full inventory (5 slots) leaves the coins on the corpse: bag the
            # scrolls and pick them up before the sacrifice destroys them
            self.coins_left = False
            self.stow()
            g = self.cmd("get coins corpse")
            if "can't carry that many items" in g and self.has_item(r"bag of holding"):
                # coins take a slot when all 5 are full: 67 pickups failed by 11-13.
                # Bag a spare light, else a second food (eating looks only in
                # the inventory, so one stays out), and try again
                inv = getattr(self, "inv", [])
                foods = [i for i in inv if self.is_food(i)]
                spare = next((i for i in inv if LIGHT_ITEM.search(i)), None) \
                    or (foods[1] if len(foods) > 1 else None) \
                    or next((i for i in inv if POTION_ITEM.search(i)
                             and getattr(self, "inv_n", {}).get(i, 1) > 1), None)
                if spare and "You put" in self.cmd(f"put {self.item_kw(spare)} bag"):
                    self.inventory()
                    g = self.cmd("get coins corpse")
            log.info("coins left on corpse: %s", PROMPT_RE.sub("", g).strip()[:80])
        if result == "win" and self.state.get("deity") and not self.fighting:
            if getattr(self, "disarm_kw", None):
                kw, self.disarm_kw = self.disarm_kw, None
                g = self.cmd(f"get {kw}")
                w = self.cmd(f"wield {kw}") if "You get" in (g or "") else ""
                log.info("disarmed weapon after the fight: %s / %s",
                         PROMPT_RE.sub("", g or "").strip()[:60], PROMPT_RE.sub("", w or "").strip()[:60])
            t = self.cmd("sacrifice corpse")
            if "takes note" in t or "sacrifice" in t.lower():
                self.state["sacrifices"] = self.state.get("sacrifices", 0) + 1
        if line:
            st = self.state["mob_stats"].setdefault(line, {})
            key = {"win": "wins", "flee": "flees"}[result]
            st[key] = st.get(key, 0) + 1
            st["level"] = self.level
            log.info("fight %s vs %s, hp %d->%d/%d", result, line[:50],
                     start_hp, self.hp, self.maxhp)
            if result == "win" and getattr(self, "last_dead_at", 0) > fight_start - 5:
                self.note_line_kill(line)
            if result == "win" and not self.fighting:
                self.learn_alignment(line)
        elif result == "win" and getattr(self, "last_dead_at", 0) > fight_start - 5:
            # a fight the mob started has no room line (10 of 128 paid fights on
            # 12-18; the Ouranos drunk attacks first): count it when its short
            # name belongs to one line only
            dead = getattr(self, "last_dead_name", None)
            cands = [l for l, s in self.state["mob_stats"].items() if s.get("name") == dead] \
                if dead else []
            if len(cands) == 1:
                self.note_line_kill(cands[0])
            elif dead and not cands:
                self.note_line_kill("~" + dead)
        # townsfolk flee wounded ("a citizen of knat leaves south. ... flees head
        # over heels!"), and the fight counted as a win with no kill: two in a
        # row at Knat on 11-12, alignment unmoved. Follow it one room and finish it
        fled = getattr(self, "foe_fled", None)
        if line and result == "win" and fled and fled[0] > fight_start \
                and getattr(self, "last_dead_at", 0) < fled[0] and self.align_hunting() \
                and not getattr(self, "pursuing", False) and self.room and not self.fighting:
            self.pursue(fled)
        # "You receive 0 experience points." is about that mob's level, not the
        # area: other mobs there still pay. Drop just that mob from now on.
        xp = getattr(self, "last_xp", None)
        if xp is not None and line and result == "win" and not self.fighting:
            st = self.state["mob_stats"].setdefault(line, {})
            dead = getattr(self, "last_dead_name", None)
            if dead:
                st["name"] = dead
            name = self.mob_name(line)
            if xp == 0 and self.kill_times(line) >= 20:
                log.info("kill cap: %s killed %d times; pays again once %d other kinds "
                         "have been killed", line[:50], self.kill_times(line), self.killtrack_size())
            elif xp == 0:
                if not st.get("noxp") or not st.get("noxp_checked"):
                    log.info("no experience from %s any more; not hunting it", line[:50])
                st["noxp"] = self.level
                st["noxp_checked"] = True
            else:
                if xp >= BRAVE_PAID_XP and (self.map.rooms.get(self.room) or {}).get("area") \
                        in self.brave_areas():
                    self.state["brave_paid_at"] = time.time()
                if xp >= BRAVE_PAID_XP:
                    self.state["paid_at"] = time.time()
                    area = (self.map.rooms.get(self.room) or {}).get("area")
                    if area:
                        self.state.setdefault("paid_areas", {})[area] = time.time()
                    if self.on_mainland():
                        self.state["mainland_paid_at"] = time.time()
                if st.pop("noxp", None):
                    log.info("%s pays experience again (%d)", line[:50], xp)
                st.pop("noxp_checked", None)
                if name and self.kill_times(line) <= 1:
                    best = self.state.setdefault("best_xp", {})
                    best[name] = max(best.get(name, 0), xp)
        self.last_xp = None
        if self.room:
            self.localize()
        # badly hurt in a brave area (the sewers): read a scroll of return rather
        # than walk out. On 11-14 a slime caught it at 120 hp on the way to a
        # healer and it fled four times (45,570 xp each); a wraith took it to 78
        area = (self.map.rooms.get(self.room) or {}).get("area") if self.room else None
        if not self.fighting and area in self.brave_areas() and self.hp < 0.5 * self.maxhp:
            self.recite_return("hurt in %s, hp %d/%d" % (area, self.hp, self.maxhp))
        # in a first_areas area (the Sands) under walk()'s 80%: the scroll now,
        # the inventory at home. At 19:56 on 12-14 a win at 502/924 spent ~4 s
        # on a looted ring (look, equipment, compare, drop, sacrifice, save),
        # an aggressive troll came in, and after the flee and step away it
        # caught the recite: "You recall from combat!" (-705,700)
        if not self.fighting and area in self.cfg.get("first_areas", []) \
                and self.map.fence is not None and self.hp < 0.8 * self.maxhp \
                and self.recite_return(f"hp {self.hp}/{self.maxhp} after a win in {area}: "
                                       f"the scroll before the inventory"):
            return
        self.manage_inventory()

    def pursue(self, fled):
        """Follow a wounded foe that fled one room and fight it there."""
        _, name, d = fled
        nxt = self.map.rooms[self.room]["exits"].get(d)
        r = self.map.rooms.get(nxt) if nxt else None
        if not r or r["safe"] or r["danger_level"] >= self.level or self.strong_bystander(nxt) \
                or (self.peaceful(r.get("area")) and not self.town_open(nxt)) \
                or self.hp < 0.6 * self.maxhp:
            return
        log.info("pursuing %s %s to #%s", name[:40], d, nxt)
        if not self.move(d, expect_room=nxt):
            return
        if self.fighting:
            self.fight_loop(None)
            return
        tgt = self.pick_target()
        if tgt and name.lower().split()[-1] in tgt[0].lower():
            self.pursuing = True
            try:
                self.fight(*tgt)
            finally:
                self.pursuing = False

    # ---------------------------------------------------------------- upkeep
    def knows(self, skill):
        return self.state.get("skills", {}).get(skill, 0) > 0

    def inventory(self, retry=True):
        t = self.cmd("inventory", expect=r"carrying")
        if retry and re.search(r"carrying\([1-9]\d*/\d+\):\s*Nothing\.", t):
            # "You are carrying(5/5): Nothing." -- a second look lists them. Seen
            # that way the chieftan's war axe was never compared, then dropped as
            # "inventory full" by the next listing
            return self.inventory(retry=False)
        items = []
        stacks = {}
        m = re.search(r"carrying\((\d+)/(\d+)\)", t)
        cap = (int(m.group(1)), int(m.group(2))) if m else (0, 5)
        grab = False
        for l in t.split("\n"):
            if "carrying" in l:
                grab = True
                continue
            if grab:
                s = l.strip()
                if not s or s.startswith("Weight") or PROMPT_RE.search(s):
                    if s.startswith("Weight"):
                        break
                    continue
                if s != "Nothing.":
                    name = re.sub(r"\s*\(\d+\)$", "", s)
                    items.append(name)
                    n = re.search(r"\((\d+)\)$", s)
                    stacks[name] = stacks.get(name, 0) + (int(n.group(1)) if n else 1)
        self.inv = items
        self.inv_n = stacks
        self.inv_cap = cap
        return items, cap

    def has_item(self, pat):
        return any(re.search(pat, i, re.I) for i in getattr(self, "inv", []))

    def item_kw(self, name):
        name = re.sub(r"^(?:\([^)]*\)\s*)+", "", name)   # "(Magical) ..." flags
        words = [w.lower() for w in re.findall(r"[A-Za-z]+", re.sub(r"'s\b", "", name))
                 if len(w) > 1 and w.lower() not in ("a", "an", "the", "of", "pair", "some",
                                                     "with", "filled", "and")]
        return words[-1] if words else name.split()[-1]

    def item_kws(self, name):
        """Keyword guesses for an item, most likely first ('a vial filled with
        golden liquid' -> liquid, vial, golden ...). Item flags like "(Magical)"
        aren't keywords: "drop magical" could hit the bag of holding."""
        name = re.sub(r"^(?:\([^)]*\)\s*)+", "", name)
        words = [w.lower() for w in re.findall(r"[A-Za-z]+", re.sub(r"'s\b", "", name))
                 if len(w) > 1 and w.lower() not in ("a", "an", "the", "of", "pair", "some",
                                                     "with", "filled", "and")]
        out = []
        for w in [words[-1]] + words if words else []:
            if w not in out:
                out.append(w)
        out = out[:4]
        # plural short descriptions with singular keywords: "robes of
        # meditation" is `robe mage`, and sat undroppable for a day
        for w in list(out):
            if len(w) > 3 and w.endswith("s") and w[:-1] not in out:
                out.append(w[:-1])
        return out or [name.split()[-1]]

    def use_item(self, verb, name):
        """Run `verb <kw>` trying keywords until the game recognises the item.
        Returns the server reply, or None if no keyword worked."""
        cache = self.state.setdefault("item_kw", {})
        if len(cache.get(name, "xx")) < 2:
            cache.pop(name, None)   # a fragment: "s" (from "wayfarer's") was a scroll
        kws = ([cache[name]] if name in cache else []) + self.item_kws(name)
        for kw in kws:
            t = self.cmd(f"{verb} {kw}")
            low = t.lower()
            if re.search(r"do not have|don't have|can't find|see no|is no .* here|"
                         r"not here|don't sell|doesn't sell|try 'list'", low):
                if cache.get(name) == kw:
                    cache.pop(name)     # a guess cached on a non-answer
                continue
            # the keyword found some other item: "eat s" -> "You try to nibble on a
            # scroll of identify..." 176 times on 11-18 (1 cp of Hilorex food each,
            # never eaten; 177 cp -> 0, then a prayer for want of food)
            m = re.search(r"try to nibble on (.+?)\.\.\.", t)
            if m and verb == "eat" and m.group(1).lower() not in name.lower():
                if cache.get(name) == kw:
                    cache.pop(name)
                continue
            cache[name] = kw
            return t
        return None

    def manage_inventory(self):
        # look at what is really wielded: poison's "too weak to wield" unwields
        # without our noticing, and at L22 the stale self.weapon made the very
        # same massive longsword "no better than itself" -- dropped, sacrificed
        self.worn_count()
        items, (n, cap) = self.inventory()
        for it in items:
            if KEEP_ITEM.search(it) or self.is_food(it):
                continue
            name = re.sub(r"\s*\(\d+\)$", "", it).lower()
            unfit = self.state.setdefault("unwearable", [])
            # "It won't fit overtop of what you're already wearing.": a spiked warg
            # collar was compared with a belt and re-tried 59 times in an hour
            # identify even the unfit: "unwearable" weapons were judged against
            # a better one. After the L22 loss the bot sacrificed every war axe
            # the goblin chieftan dropped while fighting with a gleaming longsword
            self.identify(it)
            verdict = self.id_verdict(it)
            if verdict == "better" and name in unfit:
                unfit.remove(name)
            c = "looks worse" if name in unfit else (self.use_item("compare", it) or "").lower()
            if verdict == "worse":
                log.info("identify rules out %s", it)
                c = "looks worse"
            elif verdict == "better":
                c = "looks better"
            # its slot is empty: wear it. `compare ring` with no ring on compared
            # two carried orc's rings ("look about the same"), and it sacrificed
            # every one while its finger was bare (11-11)
            info = self.id_info(name) or {}
            slot = "light" if info.get("type") == "light" else info.get("wear")
            if slot and slot in getattr(self, "empty_slots", set()) \
                    and info.get("level", 0) <= self.level and name not in unfit:
                c = "looks better"
            kw = self.state.get("item_kw", {}).get(it, self.item_kw(it))
            if "looks better" in c or "aren't wearing anything comparable" in c \
                    or "nothing to compare" in c:
                hit0 = self.hitroll()
                w = self.cmd(f"wear {kw}").lower()
                worse = re.search(r"looks better than (.+?)\.", c)
                if not worse and re.search(r"cannot dual wield|already wear|won't fit", w):
                    # identify's "better" replaces compare's text, and a lagged
                    # compare comes back as the last command's output: name what
                    # comes off ourselves. On 12-17 the bought khopesh ("cannot
                    # dual wield") and elven chain gorget were sacrificed that way
                    out = self.swap_out(info, slot)
                    if out:
                        worse = re.match(r"(.+)", out)
                # a weapon with one already wielded and a shield held: "You cannot
                # dual wield while holding a shield!" At 16:33 on 12-05 the quill
                # pen it had hunted for hours (better than the gleaming longsword)
                # was dropped and sacrificed that way: swap like a full slot
                if ("won't fit" in w or "cannot dual wield" in w or "already wear" in w) and worse:
                    # the slot is taken: take off what compare says is worse, try
                    # again, and put it back if the new one still won't go on
                    okw = self.item_kw(worse.group(1))
                    self.cmd(f"remove {okw}")
                    w = self.cmd(f"wear {kw}").lower()
                    if not re.search(r"you (wear|wield|hold|don|fit|place|slip)", w):
                        self.cmd(f"wear {okw}")
                    else:
                        log.info("swapped %s for %s", worse.group(1), it)
                if re.search(r"won't fit|can't wear|cannot wear|you can't use", w):
                    log.info("can't wear %s: %s", it, w.strip().split("\n")[0][:60])
                    if name not in unfit:
                        unfit.append(name)
                    c = "looks worse"
                hit1 = self.hitroll() if re.search(
                    r"you (wear|wield|hold|don|fit|place|slip)", w) else None
                if hit0 is not None and hit1 is not None and hit1 < hit0 \
                        and verdict != "better":    # weapon_score already weighs hitroll
                    # compare only weighs armour: an ankheg's exoskeleton took
                    # hitroll from 14 to 2. Take it off and put the old one back
                    log.info("%s costs hitroll %d -> %d: taking it off", it, hit0, hit1)
                    self.cmd(f"remove {kw}")
                    off = re.search(r"you stop using (.+?)\.", w)
                    if off:
                        self.cmd(f"wear {self.item_kw(off.group(1))}")
                    elif worse:
                        self.cmd(f"wear {self.item_kw(worse.group(1))}")
                    if name not in unfit:
                        unfit.append(name)
                    w = ""
                    c = "looks worse"
                if "you wear" in w or "you wield" in w or "you hold" in w \
                        or "you don" in w or "you fit" in w or "you place" in w \
                        or "you slip" in w:
                    name = re.sub(r"\s*\(\d+\)$", "", it).lower()
                    off = re.search(r"you stop using (.+?)\.", w)
                    pair = "|".join(sorted([name, off.group(1)])) if off else None
                    swaps = self.state.setdefault("swaps", {})
                    if off and off.group(1) != name and BURNABLE_LIGHT.search(name) \
                            and not BURNABLE_LIGHT.search(off.group(1)):
                        # a torch never displaces a lasting light: put it back
                        log.info("%s displaced %s; wearing %s again and dropping %s",
                                 name, off.group(1), off.group(1), name)
                        self.use_item("wear", off.group(1))
                        nkw = self.item_kw(name)
                        self.cmd(f"drop {nkw}")
                        self.cmd(f"sacrifice {nkw}")
                        continue
                    if off and off.group(1) != name and swaps.get(pair, 0) >= 1:
                        # these two keep replacing each other: keep this, drop that
                        log.info("%s and %s keep swapping; dropping %s", name, off.group(1),
                                 off.group(1))
                        okw = self.item_kw(off.group(1))
                        self.cmd(f"drop {okw}")
                        self.cmd(f"sacrifice {okw}")
                        continue
                    if f"stop using {name}." not in w:
                        if pair:
                            swaps[pair] = swaps.get(pair, 0) + 1
                        log.info("now wearing %s", it)
                        continue
                    c = "about the same"    # swapped for an identical one: a spare
            if not self.wielding and (self.id_info(it) or {}).get("type") == "weapon":
                continue    # never throw away a weapon while bare-handed
            if "looks better" in c and "looks worse" not in c and self.has_item(r"bag of holding"):
                # better but it didn't go on: into the bag, never sacrificed
                # (the khopesh and gorget, 345 cp of gear_buy, on 12-17)
                log.info("%s looks better but didn't go on; keeping it in the bag", it)
                self.cmd(f"put {kw} bag")
                continue
            if n >= cap - 1 or "looks worse" in c or "about the same" in c:
                self.cmd(f"drop {kw}")
                self.cmd(f"sacrifice {kw}")
                n -= 1
        # remove whatever got swapped out
        items, (n, cap) = self.inventory()
        # still full: food must fit, so drop what we can live without (keys last)
        # cursed stones ("You can't let go of it.") are skipped: on 12-09 a pink
        # and a pink-and-green stone were the first two picks every time, 10/10
        # stayed full, and it starved at Hilorex from 15:43 (carrot: "can't carry")
        nodrop = self.state.setdefault("nodrop", [])
        spare = sorted((it for it in items if not self.is_food(it)
                        and re.sub(r"\s*\(\d+\)$", "", it) not in nodrop
                        and not re.search(r"potion|vial|elixir|pill|scroll|bag of holding|"
                                          r"waterskin|flask|canteen", it, re.I)),
                       key=lambda it: "key" in it.lower())
        for it in spare[:max(0, n - (cap - 2))]:
            log.info("inventory full: dropping %s", it)
            # keyword guesses until one works: "drop meditation" didn't find the
            # robes of meditation, which held a slot from 02:48 to 12:07 on 11-29
            t = self.use_item("drop", it)
            if t is not None and "can't let go" in t:
                log.info("%s is cursed (can't drop it): skipping it from now on", it)
                nodrop.append(re.sub(r"\s*\(\d+\)$", "", it))
                continue
            if t is not None:
                kw = self.state.get("item_kw", {}).get(it, self.item_kw(it))
                self.cmd(f"sacrifice {kw}")

    def set_goal(self, goal):
        """Show the current aim as our title ("Cartobot is hunting in ...") on
        `who`. Sent when it changes, at most every 10s; step() sends a late one."""
        self.goal = goal[:50]   # SMAUG cuts titles at 50 characters
        if self.goal != getattr(self, "title_sent", None) \
                and time.time() - getattr(self, "last_title", 0) >= 10:
            self.last_title = time.time()
            self.title_sent = self.goal
            self.cmd("title " + self.goal)

    def area_of(self, rid, default="the wilds"):
        return self.map.rooms.get(rid, {}).get("area") or default

    def rest(self, idle=False, in_place=False):
        """Sleep until healed. in_place: too exhausted to move, so skip walking
        anywhere first."""
        if self.fighting:
            return
        self.cure_poison()
        if in_place:
            log.info("too exhausted to move; resting here (mv %d/%d)", self.mv, self.maxmv)
            return self.sleep_until_healed(idle)
        # best place to heal: a healer's room, then the Magical Room / no-fight
        # rooms. Only worth the walk for hp; movement comes back anywhere.
        haven = kind = None
        need_hp = self.hp < 0.7 * self.maxhp
        # config rest_here_areas: rest where we stand. Ouranos' Dulhan village
        # has no aggressive mob, and the healer walk (22 steps) went down out of
        # it, so each fight cost a scroll of flying to come back (12-18)
        if (self.map.rooms.get(self.room) or {}).get("area") in self.cfg.get("rest_here_areas", []):
            need_hp = False
        for kind, test, limit in (("healer", self.is_healer_room, 40),
                                  ("safe", self.is_haven, 30)):
            if not need_hp or not self.room:
                break
            haven = self.map.path_to(self.room, test, self.level)
            if haven is None:
                # deep in quarantined rooms (braving): walking out beats sleeping here
                haven = self.map.path_to(self.room, test, self.level + QUARANTINE_SLACK)
                # ...but not back past what we just fled: at 18:40 on 11-20 a flee
                # from a bristle boar left it at 129 hp in a dead end (#21072),
                # the slack let the healer walk through #21071 (just shut to L29),
                # and the boar cost a second flee
                fresh = getattr(self, "fresh_quarantine", {})
                if haven and any(time.time() - fresh.get(t, 0) < 900 for _, t in haven):
                    haven = None
            # never into a first_areas area (the Sands) to rest from outside it:
            # at 18:37 on 12-13, hurt to 552/815 at #1099 before the Sands, the
            # "safe room (7 steps)" lay north through the desert, and a yellow
            # dragon and the lamia met it in #6446 (a flee, 203k)
            firsts = self.cfg.get("first_areas", [])
            if haven and (self.map.rooms.get(self.room) or {}).get("area") not in firsts \
                    and any((self.map.rooms.get(t) or {}).get("area") in firsts for _, t in haven):
                haven = None
            if haven is not None and len(haven) <= limit:
                break
            haven = None
        if not idle:
            self.set_goal("is resting to heal")
        # badly hurt with a long walk through rooms shut before: read a scroll
        # instead. At 16:20 on 11-24 a trapper left it at 124/430 hp in #1051
        # (Tunnels under Orborlon); the 24-step healer walk went west into
        # #1050, the cave fisher's room, and it fled and died (favor loved -> honored)
        if haven and self.hp < 0.35 * self.maxhp and len(haven) > 8:
            # only rooms shut near our level count: at 17:32 on 11-28 (L32) the
            # tower's #18001, shut to L24 long ago, sent a scroll home 20 steps
            # from a healer, ending a fresh stay (another 50 cp and 15 minutes)
            shut = [t for _, t in haven
                    if self.map.rooms.get(t, {}).get("danger_level", 0) >= self.level - QUARANTINE_SLACK]
            if shut and self.recite_return(
                    f"hp {self.hp}/{self.maxhp}: {len(haven)} steps to a {kind} room past #{shut[0]}"):
                haven = None
        # hurt on a mainland stay with no healer or safe room inside the fence:
        # read a scroll home (the stay resumes by ship). At 23:47 and 23:59 on
        # 11-27 it rested where it stood at 162 and 79 hp, was attacked asleep,
        # fled five times and prayed out (favor loved -> cherished)
        # haven None is "none found"; [] is "we're in it": at 02:16 on 12-08 it
        # stood in a healer room (#21052) at 195 hp and read a scroll home
        # in a first_areas area (the Sands: aggressive -1000s roam) from 60%: at
        # 06:50 on 12-11 it rested at 332/795 (42%) in #6325, was attacked at 168
        # and fled (~186k)
        roam = ((self.map.rooms.get(self.room) or {}).get("area") or "") \
            in self.cfg.get("first_areas", [])
        if haven is None and need_hp and self.map.fence is not None \
                and self.hp < (0.6 if roam else 0.4) * self.maxhp \
                and self.recite_return(f"hp {self.hp}/{self.maxhp} on the mainland, no haven"):
            return
        # ...and from the Sands a long walk to a healer goes back through the
        # tunnels' aggressive trapper and ambushing rats: at 09:00 on 12-11 it set
        # off at 546/841, hungry with no food, 39 steps, and fled a rat at #1046
        # ...and no Sands room is safe to rest in: at 22:00 on 12-11 a troll broke
        # its rest at 669, and the 7-step walk to another "safe" room at 500/804
        # (the shifting exits put it off course) met a troll: 500 -> 90 hp. Below
        # 70% (need_hp) in a first_areas area, read the scroll, near haven or not
        if roam and need_hp and self.map.fence is not None \
                and self.recite_return(f"hp {self.hp}/{self.maxhp} in {self.area_of(self.room)}, "
                                       f"{len(haven) if haven else 'no'} steps to a {kind or 'safe'} room: "
                                       f"no Sands room is safe to rest in"):
            return
        # just fled on a mainland stay: what beat us hunts us. At 13:51 on 12-05
        # the blond girl in Dell (L30, ~900 hp) beat it to 194 hp; it walked 5
        # steps to rest, she followed ("Alas, we meet again") and two more flees
        # cost 140k xp each. Read a scroll home instead (the stay resumes by ship)
        # ...unless a scroll already took us away after that flee: on 12-17 every
        # Willowland flee read one at once and a second one here in Blackmoor
        if self.map.fence is not None and self.hp < 0.45 * self.maxhp \
                and time.time() - self.state.get("last_flee", 0) < 300 \
                and getattr(self, "recalled_at", 0) < self.state.get("last_flee", 0) \
                and self.recite_return(f"hp {self.hp}/{self.maxhp}: fled, and it will hunt us"):
            return
        if haven:
            log.info("going to rest in a %s room (%d steps)", kind, len(haven))
            # blown off course: at 14:19 on 12-07 the Sands of Fire wind dropped
            # it in #6389 on the way to rest, it slept beside a desert troll and
            # fled (148k xp, favor). Re-path to the haven instead of lying down
            for _ in range(3):
                self.walk(haven, stop_for_mobs=False, urgent=True)
                if self.fighting or not self.room or self.room not in self.map.rooms \
                        or test(self.room):
                    break
                log.info("off course in #%s; re-pathing to a %s room", self.room, kind)
                haven = self.map.path_to(self.room, test, self.level + QUARANTINE_SLACK)
                if not haven:
                    break
        elif self.room and self.near_danger():
            self.retreat()
        # top up before lying down (the Magical Room is next to a fountain)
        if self.thirsty:
            self.handle_thirst()
        if self.hungry:
            self.handle_hunger()
        need = ("water" if self.parched and not self.water_known() else
                "food" if self.starving and not self.food_known() else None)
        why = f"too {'thirsty' if need == 'water' else 'hungry'} to sleep"
        # a scroll first: the prayer costs ~450 favor
        if need and (self.recite_return(why) or self.supplicate_recall(why)):
            return
        if need and self.mv >= 0.3 * self.maxmv and self.hp >= 0.5 * self.maxhp:
            log.info("too %s to sleep; foraging for %s",
                     "thirsty" if need == "water" else "hungry", need)
            if self.forage():
                return
            # nowhere left to look: sleep anyway; it will wake us
        self.sleep_until_healed(idle)

    def cure_poison(self):
        """Poisoned (seen in the last 2 minutes, not worn off): quaff a potion
        of cure poison if we carry one. True if it did."""
        if self.fighting or time.time() - getattr(self, "poisoned_at", 0) > 120:
            return False
        if not self.have(CURE_POISON):
            return False
        pot = self.fetch(CURE_POISON)
        t = self.use_item("quaff", pot) if pot else None
        log.info("poisoned: quaff %s: %s", pot,
                 PROMPT_RE.sub("", t or "").strip().split("\n")[0][:80])
        self.poisoned_at = 0
        self.inventory()
        return t is not None

    def wet_room(self, rid):
        r = self.map.rooms.get(rid) if rid else None
        return bool(r) and (r.get("drowns") or bool(WET_ROOM.search(r.get("name", ""))))

    def leave_water(self):
        """Don't lie down in water: at 18:42 and 20:02 on 12-07 the tunnel patrol
        ended in #1089 (An Underground Lake), it slept there to wait for
        respawns, sank (729 -> 523 hp in 8 s) and read a scroll home, ending
        the stay. Walk to the nearest dry room first."""
        if not self.wet_room(self.room) or self.fighting or self.mv < 5:
            return
        path = self.map.path_to(self.room, lambda rid: not self.wet_room(rid), self.level) \
            or self.map.path_to(self.room, lambda rid: not self.wet_room(rid),
                                self.level + QUARANTINE_SLACK)
        if path and len(path) <= 10:
            log.info("#%s is water: %d steps to a dry room to rest", self.room, len(path))
            self.walk(path, stop_for_mobs=False, urgent=True)

    def sleep_until_healed(self, idle=False):
        self.leave_water()
        # never asleep in a config rounds room: its mob comes back there with
        # the area's reset, and a sleeper takes double damage with no parry or
        # dodge (the foreman: five swings a round). The stay patrol's "resting
        # while mobs respawn" rests wherever it stands
        for r in self.cfg.get("rounds", []):
            if self.room == str(r["room"]) and r.get("out") and not self.fighting:
                self.move(r["out"])
        log.info("resting hp %d/%d mv %d/%d", self.hp, self.maxhp, self.mv, self.maxmv)
        if "calm yourself down" in self.cmd("sleep"):
            self.cmd("rest")    # a fevered mind can't sleep: it stood "resting" for hours
        end = time.time() + 600
        idle_until = time.time() + 120  # idle naps: give mobs time to respawn
        low_hp = self.hp
        while time.time() < end:
            t = self.read(timeout=15)
            self.cmd("")
            attacked = "fighting YOU" in t or self.fighting
            if self.hp <= 0:
                continue  # incapacitated: nothing to do but wait
            # out of movement in deep water it drowns asleep ("choke on a mouthful
            # of water"): died that way at L19 in Sanctuary Lake (#9742)
            if "mouthful of water" in t:
                if self.room in self.map.rooms:
                    self.map.rooms[self.room]["drowns"] = True
                self.cmd("wake")
                self.cmd("stand")
                # a scroll first: at "ignored" favor the prayer was refused and
                # it drowned in #9743 with return scrolls in its bag
                if self.recite_return("drowning, too exhausted to swim") \
                        or self.supplicate_recall("drowning, too exhausted to swim"):
                    return
            # hunger/thirst drain hp too, so only a big drop counts as an attack
            if attacked or self.hp < low_hp - 0.1 * self.maxhp:
                log.info("attacked while resting (hp %d)", self.hp)
                self.last_attacked = time.time()
                self.cmd("wake")
                self.cmd("stand")
                if self.fighting:
                    self.fight_loop(None)
                else:
                    self.retreat()
                return
            low_hp = self.hp
            if POISONED_RE.search(t) and self.have(CURE_POISON):
                self.cmd("wake")
                self.cmd("stand")
                self.cure_poison()
                self.cmd("sleep")
                continue
            if re.search(r"shiver and suffer|BLEEDING", t) and self.hp < 0.3 * self.maxhp \
                    and self.recall_ready():
                # poison/bleeding outpaces sleep: at L18 in the lower sewers it
                # bled from 65 to 56 hp asleep, where wanderers kept attacking
                self.cmd("wake")
                self.cmd("stand")
                if self.supplicate_recall("poisoned or bleeding while resting"):
                    return
            # a config round has come due: up. With nothing to hunt between
            # rounds the idle naps run two minutes each, and at 15:01 on 12-19
            # one began 7 s before the round was due
            if self.round_due():
                break
            if idle:
                if time.time() > idle_until:
                    break
            elif self.hp >= 0.95 * self.maxhp and self.mv >= 0.7 * self.maxmv:
                break
            if ((self.thirsty and self.water_known()) or (self.hungry and self.food_known())) \
                    and self.mv >= 0.2 * self.maxmv:
                log.info("woke up to eat/drink")
                break
            if PARCHED_RE.search(t) and (self.water_known() or self.mv >= 0.3 * self.maxmv
                                           or self.recall_ready()):
                log.info("woken by thirst")
                break
            if STARVING_RE.search(t) and (self.food_known() or self.mv >= 0.3 * self.maxmv
                                            or self.recall_ready()):
                log.info("woken by hunger")
                break
            if self.tell_queue:
                break  # answer it; rest resumes next step
        self.cmd("wake")
        self.cmd("stand")

    def is_healer_room(self, rid):
        r = self.map.rooms[rid]
        if r["danger_level"] >= self.level:
            return False
        return r.get("healer", False) or any(HEALER_MOB.search(t) for t in r["things"])

    def is_haven(self, rid):
        r = self.map.rooms[rid]
        return r["name"] == "Magical Room" or (r["safe"] and r["danger_level"] < self.level)

    def near_danger(self):
        r = self.map.rooms.get(self.room)
        if r is None:
            return False
        if r["danger_level"] >= self.level:
            return True
        return any(t and t != "X" and t in self.map.rooms
                   and self.map.rooms[t]["danger_level"] >= self.level
                   for t in r["exits"].values())

    def retreat(self, dist=3):
        """Walk to a room at least `dist` steps away that isn't next to danger
        and has no known mobs in it, to rest in peace."""
        if not self.room:
            return
        depth = {self.room: 0}
        q = deque([self.room])
        order = []
        while q:
            cur = q.popleft()
            order.append(cur)
            if depth[cur] >= dist + 3:
                continue
            for d, nxt in self.map.rooms[cur]["exits"].items():
                if nxt and nxt != "X" and nxt in self.map.rooms and nxt not in depth \
                        and self.map.rooms[nxt]["danger_level"] < self.level:
                    depth[nxt] = depth[cur] + 1
                    q.append(nxt)

        def calm(rid):
            r = self.map.rooms[rid]
            mobs = any(self.state["mob_lines"].get(t, {}).get("kw") for t in r["things"])
            near = any(t and t != "X" and t in self.map.rooms
                       and self.map.rooms[t]["danger_level"] >= self.level
                       for t in r["exits"].values())
            return not mobs and not near
        goal = next((rid for rid in order if depth[rid] >= dist and calm(rid)), None) \
            or next((rid for rid in reversed(order)), None)
        if goal and goal != self.room:
            log.info("retreating to #%s (%s)", goal, self.map.rooms[goal]["name"])
            path = self.map.path_to(self.room, lambda rid: rid == goal, self.level)
            if path:
                for d, target in path:
                    if self.fighting or not self.move(d, expect_room=target):
                        break

    def step_away(self, flee_text, fled_from):
        """After a flee, one more room away from fled_from (see fight_loop).
        True if we moved, False if there was no exit to take, None if we're
        caught (fighting, or a mob set on us as we came in)."""
        # the flee's own room and prompt come after "You flee": with
        # FLEE_EXPECT the read can stop before that prompt (self.fighting
        # still from the last round's), so read on to it
        tail = flee_text.split("You flee")[-1] if "You flee" in flee_text else flee_text
        if not PROMPT_RE.search(tail):
            tail += self.read(timeout=1.5) or ""
        # the new room's text (and its Exits line) comes before "You flee"
        rooms = re.findall(r"<#(-?\d+)>", tail)
        here = rooms[-1] if rooms else None
        ex = re.findall(r"Exits?:\s*([^\n]*)", flee_text + tail)
        dirs = [d for d in DIRS if ex and re.search(r"\b%s\b" % d, ex[-1])]
        exits = (self.map.rooms.get(here) or {}).get("exits", {}) if here else {}
        if not dirs and exits:
            # fled into the dark ("It is pitch black ..."): no Exits line, but the
            # prompt gives the room and the map its exits. At 23:34 on 12-14 a
            # dragon's breath burned up the light, the flee landed in the dark,
            # there was no step, and the dragon caught the recite (-705,700)
            dirs = [d for d in DIRS if exits.get(d) and exits.get(d) != "X"]
        cands = [d for d in dirs if exits.get(d) != fled_from
                 and not (exits.get(d) in self.map.rooms
                          and self.map.rooms[exits[d]]["danger_level"] >= self.level + QUARANTINE_SLACK)]
        if not cands or self.fighting:
            return None if self.fighting else False
        # a room off the fight room's exits: the desert is a grid, and every
        # caught step-away on 12-15/16 (4 of 4, two of them scrolls read in
        # combat, -367,550 each) went to a room next to the fight room, so the
        # hunter's one move from there reached us. Two moves need its 6 s wait
        near = {t for t in ((self.map.rooms.get(fled_from) or {}).get("exits") or {}).values()
                if t and t != "X"} if fled_from else set()
        # (the desert's mapped exits aren't always two-way: #6398 leads to
        # #6399 but #6399's list lacks #6398, so check both directions)
        far = [d for d in cands if exits.get(d) and exits.get(d) not in near
               and fled_from not in ((self.map.rooms.get(exits[d]) or {}).get("exits") or {}).values()]
        d = random.choice(far or cands)
        ts = self.cmd(d, timeout=3)
        caught = self.fighting or re.search(
            r"fighting YOU|lunges at you|rushes at you|attacks you|you are fighting", ts, re.I)
        log.info("stepped %s from #%s after the flee%s%s", d, here,
                 "" if far else " (no room off the fight room's exits)",
                 ": caught" if caught else "")
        return None if caught else True

    def ok_to_travel(self):
        return (self.hp >= 0.5 * self.maxhp and self.mv >= 15
                and not self.fighting)

    def goto(self, goal_fn, allow=None, why=""):
        path = self.map.path_to(self.room, goal_fn, self.level, allow=allow)
        if path is None:
            path = self.map.path_to(self.room, goal_fn, self.level, allow=allow, loose=True)
            if path is None and why in SURVIVAL_TRIPS and self.hp >= 0.85 * self.maxhp:
                path = self.map.path_to(self.room, goal_fn, self.level + QUARANTINE_SLACK,
                                        allow=allow, loose=True)
                if path is not None:
                    log.info("route for %s only through quarantined rooms; taking it", why)
            if path is None:
                return False
            log.info("no mapped route for %s; trying exits backwards", why)
        if path:
            log.info("travel %s: %d steps", why, len(path))
        return self.walk(path, stop_for_mobs=False, urgent=True) or goal_fn(self.room)

    def find_room(self, pred):
        return lambda rid: pred(self.map.rooms[rid])

    def water_source(self, rid):
        """Keyword of a drinkable thing in the room, or None."""
        bad = self.state.setdefault("bad_water", [])
        for t in self.map.rooms[rid]["things"]:
            if t in bad or WATER_EXCLUDE.search(t):
                continue
            m = WATER_SRC.search(t)
            if m:
                return t, m.group(0).lower()
        return None

    def drink_here(self):
        src = self.water_source(self.room)
        if not src:
            return False
        line, kw = src
        # DoD never says "you are full": drink in batches, then ask score
        for _ in range(4):
            for _ in range(6):
                t = self.cmd(f"drink {kw}").lower()
                if "can't find" in t or "you can't drink" in t or "not here" in t \
                        or "try to drink from" in t:     # not a liquid container
                    self.state["bad_water"].append(line)
                    log.info("not drinkable: %s", line)
                    return False
                if re.search(r"not thirsty|too full|any more|you are full|bloated", t):
                    break
            self.refresh_score()
            if not self.thirsty:
                break
        log.info("drank from %s (still thirsty: %s)", kw, self.thirsty)
        self.thirsty = self.parched = False
        return True

    def water_known(self):
        # survival trips may cross quarantined rooms when healthy (see goto)
        return self.map.path_to(self.room, lambda rid: self.water_source(rid) is not None,
                                self.survival_level(), loose=True) is not None

    def survival_level(self):
        """Level to plan water/food routes at: quarantine is ignored when
        we're healthy enough to risk it."""
        return self.level + (QUARANTINE_SLACK if self.hp >= 0.85 * self.maxhp else 0)

    def roam_trip_home(self, goal_fn, why):
        """In a first_areas roam (the Sands), a long walk for water or food
        crosses aggressive L45+ mobs hurt: 12:14 on 12-11 it walked 55 steps
        for water at 436/841, met a yellow dragon at #6303, fled (186k xp) and
        48 rooms of the Sands entrance were shut to L50. The scroll home lands
        a step from the fountain. True if it recited."""
        area = self.area_of(self.room) if self.room and self.room in self.map.rooms else None
        if self.fighting or area not in self.cfg.get("first_areas", []):
            return False
        path = self.map.path_to(self.room, goal_fn, self.survival_level(), loose=True)
        if path is not None and len(path) <= 15:
            return False
        return self.recite_return(f"{why} {len(path) if path is not None else 'unknown'} steps away in {area}")

    def handle_thirst(self):
        if self.drink_here():
            return
        self.roam_trip_home(lambda rid: self.water_source(rid) is not None, "water")
        if self.goto(lambda rid: self.water_source(rid) is not None, why="water"):
            if self.drink_here():
                return
        log.info("thirsty but no known water from #%s", self.room)
        # stay thirsty so step() goes foraging; score re-checks it

    def tend_mind(self):
        """score's mental state is off (from "Your mind is racing", MENTAL_LINES):
        fill up on food and water, then rest in a safe room nearby, refilling
        every 15 minutes, until it is "You feel energetic" or better. It ate one
        herring at "You are hungry" and drank only when thirsty, so it stayed "a
        Supreme Entity" (hitroll -7) for days, and an hour's rest hungry did
        nothing. Two hours without mending: back off an hour. True if it acted."""
        ms = abs(getattr(self, "mental", 0))
        now = time.time()
        if self.fighting or now < getattr(self, "tend_backoff", 0):
            return False
        if not getattr(self, "tending", False):
            if ms < 20:
                return False
            log.info("mental state ~%d: filling up and resting it off", self.mental)
            self.tending, self.tend_since, self.tend_start_ms = True, now, ms
        if ms <= 10:
            log.info("mental state mended (~%d) after %d minutes", self.mental,
                     (now - self.tend_since) / 60)
            self.tending = False
            return False
        if now - self.state.get("race_trouble", 0) < 900 and self.state.get("alignment", 0) > 0:
            # the race message every tick keeps it up: fed rest from 14:52 to 15:42
            # on 11-10 left it a Supreme Entity. Only a lower alignment helps, so
            # let the grind hunt what lowers it (sprites in #208, prey_ok)
            if not getattr(self, "told_trouble", False):
                log.info("mental state ~%d with race trouble at alignment %d: hunting "
                         "to lower alignment instead of resting", self.mental,
                         self.state.get("alignment", 0))
                self.told_trouble = True
            return False
        self.told_trouble = False
        if now - self.tend_since > 7200:
            if ms >= self.tend_start_ms:
                log.warning("mental state still ~%d after two hours of tending; "
                            "backing off for an hour", self.mental)
                self.tend_backoff = now + 3600
                self.tending = False
                return False
            self.tend_since, self.tend_start_ms = now, ms   # mending: keep at it
        self.set_goal("is calming its mind")
        if now - getattr(self, "last_fill", 0) > 900:
            both = lambda rid: self.water_source(rid) is not None and self.is_food_room(rid)
            if both(self.room) or self.goto(both, why="food"):
                self.fill_up()
            else:
                self.handle_thirst()
                self.handle_hunger()
            self.last_fill = time.time()
        if not self.is_haven(self.room):
            path = self.map.path_to(self.room, self.is_haven, self.level)
            if path and len(path) <= 10:
                self.walk(path, stop_for_mobs=False)
        self.sleep_until_healed(idle=True)
        if time.time() - self.last_score > 180:
            self.refresh_score()
        return True

    def fill_up(self):
        """Drink and eat until full where there's water and food."""
        src = self.water_source(self.room)
        if src:
            for _ in range(10):
                t = self.cmd(f"drink {src[1]}").lower()
                if re.search(r"not thirsty|too full|any more|you are full|bloated|"
                             r"can't drink|can't find|not here", t):
                    break
        # hallucinating, the inventory is made up and SMAUG often won't find even
        # real food ("You stop reaching for it as it screams out at you in pain!"):
        # eat only what was just picked up or conjured, by that keyword, retrying
        ate, full = 0, False
        for _ in range(6):
            kw = None
            if not self.hallucinating():
                food = self.pick_food(self.inventory()[0])
                if food:
                    t = self.use_item("eat", food)
                    if t is None:
                        self.state.setdefault("edible", {})[food] = False
                        continue
                    if re.search(r"too full|you are full", t, re.I):
                        full = True
                        break
                    ate += 1
                    continue
            floor = self.floor_food(self.room)
            if floor and any("You get" in self.cmd(f"get {floor}") for _ in range(3)):
                kw = floor      # any(): stops at the first get that worked
            elif any("Avatar of" in x and "Hilorex" in x for x in self.map.rooms[self.room]["things"]):
                got = self.collect_conjured(self.cmd(
                    "say I need food", timeout=6, expect=r"gives you|suddenly appears|copper"))
                kw = (self.state.get("item_kw", {}).get(got) or (self.item_kws(got) or [None])[0]) \
                    if got else None
            if not kw:
                break
            for _ in range(6):
                t = self.cmd(f"eat {kw}")
                if re.search(r"too full|you are full", t, re.I):
                    full = True
                    break
                if re.search(r"^You (enjoy|eat|munch|devour|nibble)", t, re.M):
                    ate += 1
                    break
            if full:
                break
        log.info("filled up: drank at %s, ate %d%s", src[1] if src else "-", ate,
                 ", full" if full else "")
        self.hungry = self.starving = self.thirsty = self.parched = False

    def stock_up(self):
        """Opportunistic supplies when passing Hilorex or a fountain."""
        things = self.map.rooms[self.room]["things"]
        if any("Avatar of" in t and "Hilorex" in t for t in things):
            food = [i for i in getattr(self, "inv", []) if self.is_food(i)]
            if len(food) < 2:
                t = self.cmd("say I need food", timeout=6,
                             expect=r"gives you|suddenly appears|copper")
                self.collect_conjured(t)
        if self.thirsty and self.water_source(self.room):
            self.drink_here()
        if self.hungry:
            self.eat_scraps()

    # ---------------------------------------------------------------- shops
    def parse_list(self, t):
        """Items from a shopkeeper's `list`: [{"name", "cp"}]. Price is the
        coin amount in the brackets if there is one, else the last bare number
        (SMAUG prints [Lv Price])."""
        items = []
        for line in PROMPT_RE.sub("", t).split("\n"):
            d = DOD_SHOP_LINE.match(line)
            if d:
                coins = PRICE_RE.findall(d.group(3))
                if coins:
                    items.append({"name": d.group(2).strip(), "level": int(d.group(1)),
                                  "cp": sum(to_copper(a, u) for a, u in coins)})
                continue
            m = SHOP_LINE.match(line)
            if not m or re.search(r"price|lv", m.group(1), re.I):
                continue
            cols, name = m.group(1), m.group(2).strip()
            coins = PRICE_RE.findall(cols)
            if coins:
                cp = sum(to_copper(a, u) for a, u in coins)
            else:
                nums = re.findall(r"\d[\d,]*", cols)
                if not nums:
                    continue
                cp = int(nums[-1].replace(",", "")) if len(nums) < 3 else int(nums[1].replace(",", ""))
            items.append({"name": name, "cp": cp})
        return items

    def check_shop(self):
        """Ask every room with someone in it for a `list` once; remember shops."""
        rid = self.room
        tried = self.state.setdefault("list_tried", [])
        shops = self.state.setdefault("shops", {})
        r = self.map.rooms[rid]
        if rid in shops and time.time() - shops[rid].get("visit", 0) > 600:
            shops[rid]["visit"] = time.time()
            self.shop_here()    # passing through: top up
        if rid in tried or not r["things"]:
            return
        tried.append(rid)
        t = self.cmd("list", timeout=5)
        items = self.parse_list(t)
        if not items:
            return
        shops[rid] = {"items": items, "seen": time.time(), "visit": time.time()}
        log.info("SHOP #%s %s: %d items; raw list: %s", rid, r["name"], len(items),
                 PROMPT_RE.sub("", t).strip().replace("\n", " / ")[:400])
        self.save()
        self.shop_here()

    def note_loot(self, item, mob):
        """Remember which mob dropped an item, and where (for the items page)."""
        if re.match(r"\d[\d,]* \w+ (coins?|pieces?)\b", item) \
                or mob.lower() == self.cfg.get("name", "").lower():
            return
        e = self.state.setdefault("loot", {}).setdefault(item, {}).setdefault(
            mob, {"n": 0, "rooms": []})
        e["n"] += 1
        e["last"] = time.time()
        if self.room and self.room not in e["rooms"]:
            e["rooms"].append(self.room)

    def note_floor_items(self):
        """Remember objects seen lying in this room (lines that are not mobs)."""
        rid = self.room
        lines = self.state.get("mob_lines", {})
        for t in self.map.rooms[rid]["things"]:
            line = re.sub(r"\s*\(\d+\)$", "", t)
            info = lines.get(t) or lines.get(line)
            if info is None or info.get("kw") or not FLOOR_ITEM.search(line) \
                    or NOT_ITEM.search(line) or SCRAP.search(line) or AFFECT_LINE.search(line):
                continue
            e = self.state.setdefault("floor_items", {}).setdefault(line, {"rooms": []})
            e["last"] = time.time()
            if rid not in e["rooms"]:
                e["rooms"].append(rid)

    def parse_id(self, t):
        """What an identify told us: type, wear, level, weight, value, average
        damage, armor and affects ({"hitroll": 2, ...}); "raw" keeps it all."""
        t = PROMPT_RE.sub("", t).strip()
        info = {"raw": t[:600], "at": time.time()}
        m = re.search(r"is an? ([a-z][\w ]*?)(?:,| with|\.| special)", t, re.I)
        if m:
            info["type"] = m.group(1).lower()
        m = re.search(r"wear location:?\s*([\w ]+)", t, re.I)
        if m:
            info["wear"] = m.group(1).strip().lower()
        for key, pat in (("level", r"level (?:is )?(\d+)"), ("weight", r"weight (?:is )?(\d+)"),
                         ("value", r"value (?:is )?(\d+)"),
                         ("armor", r"armou?r class (?:is )?(-?\d+)")):
            m = re.search(pat, t, re.I)
            if m:
                info[key] = int(m.group(1))
        m = re.search(r"average(?: damage)?(?: is)?:? (\d+(?:\.\d+)?)", t, re.I) \
            or re.search(r"damage is (\d+) to (\d+)", t, re.I)
        if m:
            info["avg_damage"] = (float(m.group(1)) if m.lastindex == 1
                                  else (int(m.group(1)) + int(m.group(2))) / 2)
        aff = {}
        for k, v in ID_AFFECT.findall(t):
            aff[k.strip().lower()] = aff.get(k.strip().lower(), 0) + int(v)
        if aff:
            info["affects"] = aff
        return info

    def identify(self, name, worn=False):
        """Recite a scroll of identify on a carried item (worn=True: take it off
        first, as the scroll only finds what's in the inventory, then put it
        back on); what it says goes in state["item_ids"][name]. True if the
        item is identified."""
        ids = self.state.setdefault("item_ids", {})
        if name.lower() in ids:
            return True
        if re.search(r"\bcorpse\b", name, re.I):
            return False    # a scroll (20 cp) went on "the corpse of a wandering bard" (11-14)
        if self.hallucinating():
            return False    # the inventory is made up ("your gravestone", "your left hand")
        if not self.have(ID_SCROLL):     # cached inventory + bag: no extra commands
            return False
        scroll = self.fetch(ID_SCROLL)
        if not scroll:
            return False
        # never just "scroll": that could read a scroll of return
        skw = next((w for w in self.item_kws(scroll) if w != "scroll"), "identify")
        cache = self.state.get("item_kw", {})
        if worn:
            wkw = cache.get(name, self.item_kw(name))
            if "stop using" not in self.cmd(f"remove {wkw}").lower():
                return False
            try:
                return self.identify(name)
            finally:
                self.cmd(f"wear {wkw}")
                self.worn_count()
        for kw in dict.fromkeys(([cache[name]] if name in cache else []) + self.item_kws(name)):
            t = self.cmd(f"recite {skw} {kw}", timeout=6)
            low = t.lower()
            if re.search(r"can't find|cannot find|not here|isn't here|you don't|"
                         r"do not have|what do you|on what|nothing", low) \
                    and "object" not in low:
                continue
            info = self.parse_id(t)
            got = re.search(r"Object '(.+?)' is", t)
            if got and got.group(1).lower() != name.lower():
                # the keyword picked another item ("defense": a bracelet, not
                # the medallion): keep what we learned under its own name
                ids.setdefault(got.group(1).lower(), info)
                log.info("identify %s with '%s' read %s instead", name, kw, got.group(1))
                if not self.have(ID_SCROLL):
                    return False
                self.fetch(ID_SCROLL)
                continue
            ids[name.lower()] = info
            log.info("IDENTIFY %s: %s", name, info["raw"].replace("\n", " / ")[:300])
            self.inventory()
            return True
        log.info("identify: no keyword found for %s", name)
        ids[name.lower()] = {"raw": "", "failed": True, "at": time.time()}
        return False

    def id_info(self, name):
        ids = self.state.get("item_ids", {})
        # item flags shown with detect magic etc. ("(Magical) a war spear") aren't
        # part of the identified name
        info = ids.get(name.lower()) or ids.get(re.sub(r"^(?:\([^)]*\)\s*)+", "", name).lower())
        return info if info and not info.get("failed") else None

    @staticmethod
    def affect(a, key):
        # identify says "hit roll"/"damage roll"; older code asked for "hitroll"
        return a.get(key, 0) + a.get({"hitroll": "hit roll", "damroll": "damage roll"}[key], 0)

    def weapon_weak(self):
        """Wielding under 60% of the best weapon score we've had (kept in state
        as best_weapon), so that mob records earned with it flatter us."""
        cur = self.id_info(self.weapon) if getattr(self, "weapon", None) else None
        sc = self.weapon_score(cur) if cur else 0
        if sc > self.state.get("best_weapon", 0):
            self.state["best_weapon"] = sc
        return sc < 0.6 * self.state.get("best_weapon", 0)

    def weapon_score(self, info):
        a = info.get("affects", {})
        return info.get("avg_damage", 0) + self.affect(a, "damroll") + self.affect(a, "hitroll") / 2 \
            + self.weapon_skill_bonus(info)

    def weapon_skill_bonus(self, info):
        """Our skill with the weapon's type, in weapon_score units. fight.c
        weapon_prof_bonus_check: bonus = (learned - 50) / 10 (C division), added
        to hitting and bonus / 4 to damage. At 08:02 on 12-06 a war spear
        (piercing arms 43%, bonus 0) displaced the quill pen (short blades 95%,
        +4 to hit, +1 damage), and the pen was dropped."""
        m = re.search(r"Weapon type: ([a-z ]+)", info.get("raw", ""))
        if not m:
            return 0
        wtype = m.group(1).strip()
        skills = self.state.get("skills", {})
        name = next((k for k in skills if k.rstrip("s") == wtype.rstrip("s")
                     or k.split()[0].rstrip("s") == wtype.split()[0].rstrip("s")), None)
        if name is None:
            return 0
        b = int((skills[name] - 50) / 10)
        return b / 2 + int(b / 4)

    def fetch_floor_weapon(self):
        """Walk to a room where an identified weapon a third better than ours was
        seen lying (floor_items) and `get` it. A room where it isn't found any
        more is struck from the record."""
        cur = self.id_info(self.weapon) if self.weapon else None
        cur_s = self.weapon_score(cur) if cur else 0
        floor = self.state.get("floor_items", {})
        best = None
        for name, info in self.state.get("item_ids", {}).items():
            if info.get("type") != "weapon" or info.get("failed") \
                    or info.get("level", 0) > self.level or self.align_barred(info):
                continue
            sc = self.weapon_score(info)
            if sc < 1.33 * cur_s + 1 or (best and sc <= best[0]):
                continue
            bare = re.sub(r"^(a|an|the) ", "", name)
            for line, e in floor.items():
                rooms = [r for r in e.get("rooms", []) if r in self.map.rooms
                         and self.map.rooms[r]["danger_level"] < self.level
                         and self.map.rooms[r].get("avoid_until", 0) < self.level]
                if bare in line.lower() and rooms:
                    best = (sc, name, line, rooms)
        if not best:
            return False
        _, name, line, rooms = best
        path = self.map.path_to(self.room, lambda rid: rid in rooms, self.level)
        if path is None:
            return False
        log.info("fetching %s from the floor of #%s, %d steps", name, path[-1][1] if path
                 else self.room, len(path))
        self.set_goal("is fetching " + name)
        target = path[-1][1] if path else self.room
        if path:
            self.walk(path, stop_for_mobs=False)
        if self.room != target:
            log.info("didn't reach #%s for %s; giving it up", target, name)
            floor[line]["rooms"].remove(target)
            return True
        here = self.room
        t = self.use_item("get", name) or ""
        if re.search(r"you get", t, re.I):
            log.info("picked up %s", name)
            self.manage_inventory()
        else:
            log.info("%s is gone from #%s", name, here)
            # and from the room's things: note_floor_items re-read the stale
            # line from them every step, and at #9619 on 12-18 it tried
            # `get khopesh` 744 times in 7 minutes
            things = (self.map.rooms.get(here) or {}).get("things", [])
            for t in [t for t in things if re.sub(r"\s*\(\d+\)$", "", t) == line]:
                things.remove(t)
        if here in floor[line]["rooms"]:
            floor[line]["rooms"].remove(here)
        return True

    def align_barred(self, info):
        """The item zaps or weakens us at our alignment: identify lists
        anti-evil / anti-neutral / anti-good. The tower sword (anti-evil) cost
        hitroll 12 -> 9 at -1000 and came off, yet the grind went on hunting
        tower guards for it (12 re-plans in 6 minutes on 11-29)."""
        al = self.state.get("alignment")
        raw = (info or {}).get("raw", "").lower()
        if al is None or "anti-" not in raw:
            return False
        side = "evil" if al <= -350 else "good" if al >= 350 else "neutral"
        return f"anti-{side}" in raw

    def weapon_wanted(self):
        """Weapons worth hunting, best first: [(its name, the mob that drops it)].
        Identified weapons we may use that beat what we wield by a third, then,
        while poorly armed, never-identified weapons mobs drop. After poison
        cost it the massive longsword at L22 it fought on with the smithy's
        gleaming longsword (score 6 against 13.5) and fled from a young boy."""
        cur = self.id_info(self.weapon) if self.weapon else None
        cur_s = self.weapon_score(cur) if cur else 0
        found = []
        for name, info in self.state.get("item_ids", {}).items():
            if info.get("type") != "weapon" or info.get("failed") \
                    or info.get("level", 0) > self.level or self.align_barred(info) \
                    or self.affect(info.get("affects", {}), "hitroll") \
                    + self.affect(info.get("affects", {}), "damroll") < 0:
                continue
            sc = self.weapon_score(info)
            if sc < 1.33 * cur_s + 1:
                continue
            mobs = self.state.get("loot", {}).get(name, {})
            if mobs:
                found.append((sc, name, max(mobs, key=lambda m: mobs[m].get("n", 0))))
        wants = [f[1:] for f in sorted(found, reverse=True)]
        if cur_s >= 8:
            return wants
        # poorly armed and nothing identified will do: try a weapon some mob
        # drops that was never identified (the goblin chieftan's war axe), the
        # most often dropped first; once identified the passes above judge it
        ids = self.state.get("item_ids", {})
        drops = [(sum(m.get("n", 0) for m in mobs.values()), name, mobs)
                 for name, mobs in self.state.get("loot", {}).items()
                 if name not in ids and WEAPON_NAME.search(name)
                 and sum(m.get("n", 0) for m in mobs.values()) >= 3]   # not one-off drops
        for _, name, mobs in sorted(drops, key=lambda d: d[0], reverse=True):
            wants.append((name, max(mobs, key=lambda m: mobs[m].get("n", 0))))
        return wants

    def id_verdict(self, name):
        """'worse' when what identify said rules an item out (too high a level,
        costs hitroll/damroll, a weaker weapon), 'better' for a stronger
        weapon than the one wielded, else None (leave it to compare)."""
        info = self.id_info(name)
        if not info:
            return None
        a = info.get("affects", {})
        if info.get("level", 0) > self.level or self.align_barred(info):
            return "worse"
        if self.affect(a, "hitroll") + self.affect(a, "damroll") < 0:
            return "worse"
        if info.get("type") == "weapon" and not getattr(self, "wielding", True):
            return "better"     # anything beats bare hands
        if info.get("type") == "weapon" and "avg_damage" in info:
            cur = self.id_info(self.weapon) if self.weapon else None
            if cur and "avg_damage" in cur:
                return "better" if self.weapon_score(info) > self.weapon_score(cur) else "worse"
        # armour and trinkets: against the identified items in that slot. The
        # MUD's `compare` goes by armour class alone: on 11-27 it took black
        # thongs (+10 mv) over soft leather boots (+100 mv), and on 11-28 a
        # +1 wisdom stone over the Staff of the Wanderer (+25 mv, -10 ac)
        slot = info.get("wear")
        worn = [self.id_info(w) for w in getattr(self, "worn_by_slot", {}).get(slot, [])]
        if slot and slot != "wield" and worn and all(worn) \
                and len(worn) >= SLOTS.get(slot, ("", 1))[1]:
            if self.gear_score(info) <= min(self.gear_score(w) for w in worn):
                return "worse"
        return None

    def swap_out(self, info, slot):
        """What to take off for an item identify or compare rated better: the
        wielded weapon for a weapon, else the lowest-scored item worn in its slot."""
        if (info or {}).get("type") == "weapon" or slot == "wield":
            return self.weapon
        worn = getattr(self, "worn_by_slot", {}).get(slot, [])
        if not worn:
            return None
        return min(worn, key=lambda w: self.gear_score(self.id_info(w) or {}))

    @staticmethod
    def gear_score(info):
        """A rough worth of a non-weapon from identify: armour class, and its
        affects (hit/dam roll and stats count most, then hp, moves)."""
        a = info.get("affects", {})
        w = {"hit roll": 4, "hitroll": 4, "damage roll": 4, "damroll": 4,
             "strength": 3, "dexterity": 2, "constitution": 2, "hp": 0.3, "hit points": 0.3,
             "moves": 0.15, "armor class": -0.6, "luck": 1, "wisdom": 0.5,
             "intelligence": 0.5, "charisma": 0.3, "mana": 0.05}
        return info.get("armor", 0) * 0.6 + sum(v * w.get(k, 0.2) for k, v in a.items())

    def id_pending(self):
        """Worn items, and magical ones carried, that have never been identified."""
        ids = self.state.get("item_ids", {})
        t = self.cmd("equipment", expect=r"You are using")
        names = re.findall(r"^<[a-z ]+>\s+(?:\([^)]*\)\s+)*(.+?)\s*$", t, re.M)
        for i in getattr(self, "inv", []) + getattr(self, "bag", []):
            if i.startswith("(Magical)"):
                names.append(re.sub(r"^(?:\(\w+\)\s*)+", "", i).strip())
        return [n for n in names if n.lower() not in ids and not re.search(
            r"corpse|scroll|bag of holding|potion|vial|lantern|torch", n, re.I)]

    def identify_gear(self):
        """Identify what we wear, one unknown item per call, while we have scrolls."""
        if not self.have(ID_SCROLL):
            return False
        t = self.cmd("equipment", expect=r"You are using")
        for name in re.findall(r"^<[a-z ]+>\s+(?:\([^)]*\)\s+)*(.+?)\s*$", t, re.M):
            if name.lower() not in self.state.get("item_ids", {}):
                return self.identify(name, worn=True)
        return False

    def id_trip(self):
        """Out of identify scrolls: buy some. A known seller we can walk to is
        left to shopping_trip; otherwise sail there, or to Blackmoor (where
        they're sold) to `list` its shops until one turns out to sell them."""
        if self.have(ID_SCROLL) or time.time() - getattr(self, "last_id_trip", 0) < ID_GAP:
            return False
        self.last_id_trip = time.time()
        # look, don't trust what we last saw: on login nothing has been looked
        # at yet, and every restart had it sail to Blackmoor with scrolls in the bag
        self.inventory()
        if self.have(ID_SCROLL) or self.look_in_bag() and self.have(ID_SCROLL):
            return False
        if any(time.time() - f.get("taken_at", 0) < 900
               for f in self.state.get("fares", {}).values()):
            self.last_id_trip -= ID_GAP - 60    # just sailed: look again in a minute
        shops = self.state.get("shops", {})
        sellers = [rid for rid, sh in shops.items() if rid in self.map.rooms
                   and any(re.search(ID_SCROLL, i["name"], re.I) for i in sh["items"])]
        # money for everything we're short of (the shop sells us return and
        # flying scrolls first) and a fare, on top of what shopping keeps back
        self.look_in_bag()
        need = SHOP_RESERVE + 60
        for _, pat, short in self.missing():
            need += short * min([i["cp"] for sh in shops.values() for i in sh["items"]
                                 if re.search(pat, i["name"], re.I)] or [50])
        if self.state.get("copper", 0) < need:
            self.withdraw(need - self.state.get("copper", 0))
        # short of it, don't sail: on 11-10 it paid two 50 cp fares to Blackmoor
        # with 115 cp, too little to shop, the coins kills had earned for the
        # alignment hunt's voyage
        broke = self.state.get("copper", 0) < need
        if sellers:
            if self.map.path_to(self.room, lambda rid: rid in sellers, self.level) is not None:
                # a bag of holding first: only 5 items fit, and the scrolls go in it
                if not self.have(WANTS[0][1]):
                    bags = [rid for rid, sh in shops.items() if rid in self.map.rooms
                            and any(re.search(WANTS[0][1], i["name"], re.I) for i in sh["items"])]
                    if bags and self.goto(lambda rid: rid in bags, why="a bag of holding"):
                        self.shop_here()
                if self.goto(lambda rid: rid in sellers, why="identify scrolls"):
                    return self.shop_here()
                return False
            if any(time.time() - f.get("taken_at", 0) < 120
                   for f in self.state.get("fares", {}).values()):
                # still aboard: no path from the ship to the shop yet. Giving up
                # here let hunting walk it off the dock into Blackmoor's tower
                # clerk (329 -> 61 hp) and Crow Marsh before it ever shopped
                self.last_id_trip = 0
                self.set_goal("is sailing to buy identify scrolls")
                time.sleep(5)
                self.room = None
                self.localize()     # docked yet?
                return True
            # a 50 cp fare for 20 cp scrolls only with something waiting to be
            # identified: six voyages in four hours on 11-20, mostly for scrolls
            # it then read on junk, with return scrolls (the way out of the
            # lower sewers) competing for the same coins
            pending = self.id_pending()
            if not pending:
                return False
            log.info("identify trip: %d unknown item(s), e.g. %s", len(pending), pending[0][:40])
            area = self.map.rooms[sellers[0]].get("area") or ""
            dest = next((d for d in self.state.get("fares", {}) if d.lower() in area.lower()), None)
            if dest and not broke and self.try_voyage(dest=dest):
                self.last_id_trip = 0   # carry on to the shop as soon as we land
                return True
            return False
        tried = set(self.state.get("list_tried", []))

        def unlisted(rid):
            r = self.map.rooms[rid]
            return "blackmoor" in (r.get("area") or "").lower() and rid not in tried \
                and any(re.match(r"[A-Z]\w+, the [A-Z]", t) for t in r["things"])
        if not any(unlisted(rid) for rid in self.map.rooms):
            return False
        if self.map.path_to(self.room, unlisted, self.level) is None:
            if not broke and self.try_voyage(dest="Blackmoor"):
                # carry on as soon as we land: favor hunting had walked it
                # straight back out through the warriors' guild
                self.last_id_trip = 0
                return True
            return False
        while self.goto(unlisted, why="looking for identify scrolls"):
            self.check_shop()
            if self.have(ID_SCROLL) or self.fighting:
                break
            tried.add(self.room)
        if not self.have(ID_SCROLL) and any(unlisted(rid) for rid in self.map.rooms):
            self.last_id_trip -= ID_GAP - 60    # cut short (tired, a fight): go on soon
        return True

    def gear_todo(self):
        """config gear_buy items not yet bought: [(name, shop room, price)]."""
        # only what our level can use: "You can't use a bastard sword yet." is the
        # item's level (the shop list's level column), so it waits for that level
        done = self.state.get("gear_bought", [])
        wait = self.state.get("gear_level", {})     # name -> level a refusal said
        # bought once but its slot is empty again (worn to pieces, lost with a
        # corpse): buy it again, at most every 6 hours. The steel gauntlets
        # bought 11-28 were gone by 12-01 and the hands stayed bare
        empty = getattr(self, "empty_slots", set())
        rebuy = self.state.get("gear_rebuy", {})

        def again(n):
            raw = (self.state.get("item_ids", {}).get(n.lower()) or {}).get("raw", "")
            m = re.search(r"wear location:\s*(\w+)", raw)
            if m and m.group(1).lower() == "wield":
                # the last weapon in gear_buy that our level can use is the one
                # meant to be wielded: Gurg's gleaming longsword (L1) filling the
                # hand after the elven longsword was lost hid the empty slot
                # (20:14 on 12-12; a Sands fight with it went to 161/765 hp)
                best = [g for g in self.cfg.get("gear_buy", [])
                        if re.search(r"wear location:\s*wield",
                                     (self.state.get("item_ids", {}).get(g.lower()) or {}).get("raw", ""))
                        and wait.get(g, 0) <= self.level]
                cur = (self.weapon or "").lower()
                return bool(best) and n == best[-1] and cur and not cur.startswith("something") \
                    and n.lower() not in cur and time.time() - rebuy.get(n, 0) > 6 * 3600
            return bool(m) and m.group(1).lower() in empty \
                and time.time() - rebuy.get(n, 0) > 6 * 3600
        return [(n, rid, i["cp"]) for n in self.cfg.get("gear_buy", [])
                if n not in done or again(n)
                for rid, sh in self.state.get("shops", {}).items() if rid in self.map.rooms
                for i in sh["items"] if i["name"] == n
                and max(i.get("level", 0), wait.get(n, 0)) <= self.level]

    def gear_trip(self):
        """Buy each item in config gear_buy once, wearing it before the next
        (compare decides; inventory holds only 5). After the corpse with the
        war spear and all its armour was lost at L23 it fought in the newbie
        chest's gear at hitroll -5, while Blackmoor's armourer sold fullplate
        for 100 cp and it had 3,000 cp in the bank."""
        if time.time() - getattr(self, "last_gear_trip", 0) < ID_GAP:
            return False
        done = self.state.setdefault("gear_bought", [])
        shops = self.state.get("shops", {})
        todo = self.gear_todo()
        if not todo:
            return False
        sellers = {rid for _, rid, _ in todo}
        if self.map.path_to(self.room, lambda rid: rid in sellers, self.level) is None:
            if any(time.time() - f.get("taken_at", 0) < 120
                   for f in self.state.get("fares", {}).values()):
                time.sleep(5)       # still aboard: wait for the dock
                self.room = None
                self.localize()
                return True
            if not self.dock_reachable():
                # below the sewer drop (no walk to the dock): look again in two
                # minutes, not 30. Stamping the full gap here kept it from the
                # L28 armour for an hour on 11-20, every try made underground
                self.last_gear_trip = time.time() - ID_GAP + 120
                return False
            self.last_gear_trip = time.time()
            need = sum(cp for _, _, cp in todo) + SHOP_RESERVE + 60
            if self.state.get("copper", 0) < need:
                self.withdraw(need - self.state.get("copper", 0))
            # only with the fare and the cheapest item covered: buying keeps
            # SHOP_RESERVE back, so at 15:01 on 11-18 it sailed with 90 cp for
            # the L24 visor (23 cp), landed with 40 and could buy nothing
            fare_cp = min([f.get("copper", 50) for f in self.state.get("fares", {}).values()] or [50])
            cheapest = min(cp for _, _, cp in todo)
            if self.state.get("copper", 0) < fare_cp + cheapest + SHOP_RESERVE:
                return False
            # return scrolls first: they pay the way out of the lower sewers
            # (the lizardmen), and a gear fare at 173 cp kept the purse from
            # ever reaching a scroll trip's 242
            if self.coin_short():
                return False
            # only if Blackmoor can walk to a seller: Mistwood's elven gear is
            # behind Shadow Wood (shut to L40), and from 12-01 each gear trip
            # sailed, found no way and walked home (50 cp, 10 min each)
            if MAINLAND_ANCHOR in self.map.rooms and self.map.path_to(
                    MAINLAND_ANCHOR, lambda rid: rid in sellers, self.level) is None:
                self.last_gear_trip = time.time()
                return False
            if self.try_voyage(dest="Blackmoor"):
                self.last_gear_trip = 0     # shop as soon as we land
                return True
            return False
        self.set_goal("is buying armour")
        need = sum(cp for _, _, cp in todo) + SHOP_RESERVE
        if self.state.get("copper", 0) < need:
            self.withdraw(need - self.state.get("copper", 0))   # Blackmoor has a bank too
        if not self.goto(lambda rid: rid in sellers, why="gear") or self.room not in sellers:
            self.last_gear_trip = time.time()
            return False
        self.cmd("wake")
        self.cmd("stand")   # it had been put to sleep resting: "In your dreams, or what?"
        for name, rid, cp in todo:
            if rid != self.room:
                continue
            if self.state.get("copper", 0) < cp + SHOP_RESERVE:
                self.last_gear_trip = time.time()   # out of money: bank, then back
                break
            # a keyword only this item has here: "buy gorget" gets the leather
            # gorget listed before the plate one
            others = [i["name"].lower() for i in shops[rid]["items"] if i["name"] != name]
            uniq = [w for w in self.item_kws(name) + name.lower().split()
                    if len(w) > 2 and not any(re.search(rf"\b{w}\b", o) for o in others)]
            if uniq:
                kws = [uniq[0]]
            else:
                # none: "N.keyword", the Nth item in the list it matches. The
                # shop's order isn't always the list's ("2.sleeves" got the leather
                # sleeves, not the plate), so the other Ns are tried after it
                kw = self.item_kws(name)[0]
                names = [i["name"].lower() for i in shops[rid]["items"]]
                nth = 1 + sum(1 for o in names[:names.index(name.lower())]
                              if re.search(rf"\b{kw}\b", o))
                count = sum(1 for o in names if re.search(rf"\b{kw}\b", o))
                kws = [f"{nth}.{kw}"] + [f"{k}.{kw}" for k in range(1, count + 1) if k != nth]
            core = name.lower().split(" ", 1)[-1]
            for k in kws:
                self.state.setdefault("item_kw", {})[name] = k
                t = self.use_item("buy", name) or ""
                if core in t.lower() or not re.search(r"can't use|you buy", t, re.I):
                    break
                log.info("GEAR %s named another item; trying the next", k)
            if re.match(r"\d+\.", self.state["item_kw"].get(name, "")):
                del self.state["item_kw"][name]     # "2.leggings" means nothing once carried
            log.info("GEAR buy %s (%d cp): %s", name, cp,
                     PROMPT_RE.sub("", t).strip().split("\n")[0][:100])
            if "can't carry" in t:
                self.stow()
                t = self.use_item("buy", name) or ""
            tries = self.state.setdefault("gear_tries", {})
            if re.search(r"you buy|you now have|hands you|gives you", t, re.I):
                if name.lower() not in t.lower():
                    log.warning("GEAR wanted %s, got: %s", name, t.strip().split("\n")[0][:80])
                # stamped on every buy: empty_slots isn't re-read till the next
                # `equipment`, and at 22:17 on 12-01 it bought the girdle and the
                # diamond ring a second time straight after wearing the first
                self.state.setdefault("gear_rebuy", {})[name] = time.time()
                tries.pop(name, None)
                if name not in done:
                    done.append(name)
                self.coins()
                self.manage_inventory()     # wear it if compare says it's better
                continue
            if "can't use" in t:
                # its level is above ours (the list's level column was off, or
                # the keyword hit another item): try again a level on
                self.state.setdefault("gear_level", {})[name] = self.level + 1
                log.info("GEAR %s: can't use it yet; again at L%d", name, self.level + 1)
                continue
            tries[name] = tries.get(name, 0) + 1
            if re.search(r"can't afford", t, re.I) and tries[name] < 3:
                # the price grows with level and falls with charisma (shops.c
                # get_cost), so the list read at L41 (263 cp) is stale: read it
                # again so the next trip withdraws enough, and leave till then
                new = self.parse_list(self.cmd("list", timeout=5))
                if new:
                    shops[rid]["items"] = new
                    shops[rid]["seen"] = time.time()
                    now_cp = next((i["cp"] for i in new if i["name"] == name), None)
                    log.info("GEAR %s: can't afford it at %d cp; the list says %s cp now",
                             name, cp, now_cp)
                self.last_gear_trip = time.time()
                break
            if tries[name] >= 3 or re.search(r"don't have enough|can't afford|"
                                             r"doesn't sell|isn't selling", t, re.I):
                # asking again and again had it at the counter for minutes
                log.info("GEAR giving up on %s", name)
                if name not in done:
                    done.append(name)
                # again() (a rebuy for an empty slot) ignores gear_bought: hold it
                # 6 hours like a buy. At 16:28 on 12-13 the helm of valor refusal
                # ("can't afford") repeated 670 times at the counter in 9 minutes
                self.state.setdefault("gear_rebuy", {})[name] = time.time()
                tries.pop(name, None)   # three fresh tries after the hold
                continue
            self.last_gear_trip = time.time()   # something else is wrong: later
            break
        return True

    def have(self, pat):
        """How many carried items (bag included) match pat. A stack counts
        each piece: "a scroll of identify (5)" was 1, so every shop visit
        bought 2 more toward 3"""
        total = 0
        for names, counts in ((getattr(self, "inv", []), getattr(self, "inv_n", {})),
                              (getattr(self, "bag", []), getattr(self, "bag_n", {}))):
            for i in set(names):
                if re.search(pat, i, re.I):
                    total += counts.get(i, names.count(i))
        return total

    def missing(self):
        """WANTS entries we're short of, as (label, pattern, how many)."""
        return [(lab, pat, n - self.have(pat)) for lab, pat, n in WANTS if self.have(pat) < n]

    def buy_exact(self, name):
        """`buy 'potion cure poison'`: SMAUG's buy wants every quoted word in the
        item's keywords, so it gets this item and no other. By one keyword,
        "A potion of cure poison" bought "some black poisoning powder" four
        times in Blackmoor (#17025, 12-07). Falls back to use_item."""
        words = [w for w in re.findall(r"[a-z][a-z'-]*", name.lower())
                 if w not in ("a", "an", "the", "of", "some")]
        if len(words) >= 2:
            t = self.cmd(f"buy '{' '.join(words)}'")
            if re.search(r"you buy|you now have|hands you|gives you|can't carry|afford|"
                         r"enough (?:money|coins)", t, re.I):
                return t
        return self.use_item("buy", name)

    def shop_here(self):
        """Buy what we're missing from this room's shop, if we can afford it."""
        shop = self.state.get("shops", {}).get(self.room)
        if not shop:
            return False
        self.inventory()
        self.look_in_bag()
        bought = False
        for lab, pat, short in self.missing():
            item = next((i for i in shop["items"] if re.search(pat, i["name"], re.I)), None)
            for _ in range(short):
                if not item or self.state.get("copper", 0) < item["cp"] + self.shop_reserve(pat):
                    break
                t = self.buy_exact(item["name"]) or ""
                if "can't carry that many" in t and self.has_item(r"bag of holding"):
                    self.stow()     # 5 items fit: scrolls go in the bag
                    t = self.buy_exact(item["name"]) or ""
                log.info("buy %s (%d cp): %s", item["name"], item["cp"],
                         PROMPT_RE.sub("", t).strip().split("\n")[0][:100])
                if not re.search(r"you buy|you now have|hands you|gives you", t, re.I):
                    break
                bought = True
                self.coins()
                self.inventory()
        if bought:
            self.unblock_fly()
            self.stow()
        return bought

    def shop_reserve(self, pat):
        """Copper kept back when buying a WANTS item. Up a fly link the scroll of
        flying is the fare itself: with none in hand, keep only FLY_RESERVE."""
        # under two, since the foreman rounds (12-18): each trip down uses one
        # to come back, and going up on the last left it in Ouranos with none,
        # which meant a second trip down just to shop
        if pat == WANTS[2][1] and self.have(pat) < 2:
            return FLY_RESERVE
        return SHOP_RESERVE

    def unblock_fly(self):
        """A fly link shut for want of a scroll opens once one is bought, not
        when its timer runs out (bought 20:06, "open again" 20:22 on 12-18)."""
        if self.have(WANTS[2][1]) < 1:
            return
        for rid, cmds in self.map.links.items():
            blocked = (self.map.rooms.get(rid) or {}).get("blocked", {})
            for c in cmds:
                if (blocked.get(c) or {}).get("why") == "no flying scroll":
                    del blocked[c]
                    log.info("link %r in #%s open again: a scroll of flying in hand", c, rid)

    def light_trip(self):
        """The light slot is empty: buy the cheapest torch or lantern a known shop
        within 40 steps sells (1-3 cp: Blackmoor's #16946, Aaralae's #14116) and
        wear it. "light is an equipment slot you can wear" (Gangien, 11-11); dark
        rooms ("It is pitch black") showed it nothing at night. True if it acted."""
        if "light" not in getattr(self, "empty_slots", set()):
            return False
        # a spare from the bag first: torches and lanterns burn out in 20-30
        # minutes and every shop is a 50 cp voyage away (11-13)
        known = self.has_item(LIGHT_ITEM.pattern) \
            or any(LIGHT_ITEM.search(i) for i in getattr(self, "bag", []))
        stale = time.time() - getattr(self, "last_light_trip", 0) >= 900
        spare = self.fetch(LIGHT_ITEM.pattern) if (known or stale) else None
        if not spare and (known or stale) and self.has_item(r"bag of holding"):
            # in the dark "look in bag" says only "It is pitch black", so the
            # spares went unseen and it sailed for a lantern with four in the
            # bag (10:51 on 11-13). A light with fuel shows even in the dark: get it blind
            full = False
            for k in ("lantern", "lamp", "torch", "candle"):
                g = self.cmd(f"get {k} bag")
                if "You get" in g:
                    spare = k
                    break
                if "can't carry that many" in g:
                    full = True
                    break
            if full:
                # inventory full (5/5), and in the dark only magical items are
                # listed: it sailed for a lantern with one in the bag at 23:50 on
                # 11-17 (50 cp). Put food (blind) into the bag to free a slot
                self.stow()
                for food in ("steak", "haggis", "apple", "pear", "bread", "fig", "herring",
                             "honeycomb", "berry", "meat", "ration", "melon", "scroll"):
                    if "You get" in self.cmd(f"get {k} bag"):
                        spare = k
                        break
                    self.cmd(f"put {food} bag")
                if not spare and "You get" in self.cmd(f"get {k} bag"):
                    spare = k
                if not spare:
                    log.info("light: a spare is in the bag but the inventory is full; not sailing")
                    self.last_light_trip = time.time()
                    return False
        if spare:
            kw = self.item_kw(spare)
            w = self.cmd(f"hold {kw}")
            log.info("light from the bag: %s: %s", spare, PROMPT_RE.sub("", w).strip().split("\n")[0][:80])
            self.worn_count()
            if "light" not in getattr(self, "empty_slots", set()):
                return True
        if time.time() - getattr(self, "last_light_trip", 0) < 900:
            return False
        shops = self.state.get("shops", {})

        def light_of(rid):
            items = [i for i in shops.get(rid, {}).get("items", [])
                     if LIGHT_ITEM.search(i["name"]) and i.get("level", 0) <= self.level
                     and i["cp"] + 10 <= self.state.get("copper", 0)]
            # a lantern before a torch: torches burned out in ~20 minutes, and with
            # no light shop on the home isle each one cost a 50 cp voyage (four
            # voyages in an hour on 11-13)
            return min(items, key=lambda i: (bool(re.search(r"\btorch\b", i["name"], re.I)),
                                             i["cp"])) if items else None
        sells = lambda rid: rid in shops and rid in self.map.rooms and light_of(rid) is not None
        path = self.map.path_to(self.room, sells, self.level)
        if path is None or len(path) > 40:
            # no light shop on the home isle: the eye of Hilorex fell to scraps on
            # 11-12 and its torch burned out, and seven Northwoods rooms mapped as
            # "pitch black" (11-13). Blackmoor's #16946 is 28 steps from the
            # landing: sail when the purse covers the fare with some to spare
            fare_cp = min([f.get("copper", 50) for f in self.state.get("fares", {}).values()] or [50])
            self.last_light_trip = time.time()
            if path is None and self.state.get("copper", 0) >= fare_cp + 30 \
                    and time.time() - getattr(self, "last_fill", 0) > 900:
                # fed and watered first: landing thirsty at 12:17 on 11-14, the water
                # trip took it home by the one-way road and a second fare was needed
                both = lambda rid: self.water_source(rid) is not None and self.is_food_room(rid)
                fpath = self.map.path_to(self.room, both, self.level)
                if fpath is not None and len(fpath) <= 40:
                    if fpath:
                        self.walk(fpath, stop_for_mobs=False)
                    if both(self.room or ""):
                        self.fill_up()
                    self.last_fill = time.time()
            if path is None and self.state.get("copper", 0) >= fare_cp + 30 \
                    and self.try_voyage(want=sells, keep=20):
                log.info("light trip: sailed toward a shop that sells a light")
                # buy on landing: with the 15-minute wait still running it set off
                # on a 48-step armour hunt home instead (04:46 on 11-13)
                self.last_light_trip = 0
                return True
            return False
        self.last_light_trip = time.time()
        self.set_goal("is buying a light")
        if path and (not self.walk(path, stop_for_mobs=False) or self.room != path[-1][1]):
            return True
        item = light_of(self.room)
        if not item:
            return True
        t = self.use_item("buy", item["name"]) or ""
        log.info("buy %s (%d cp) for the light slot: %s", item["name"], item["cp"],
                 PROMPT_RE.sub("", t).strip().split("\n")[0][:80])
        if re.search(r"you buy|you now have|hands you|gives you", t, re.I):
            w = self.use_item("wear", item["name"]) or self.use_item("hold", item["name"]) or ""
            log.info("wear %s: %s", item["name"], PROMPT_RE.sub("", w).strip().split("\n")[0][:80])
            # and spares for the bag (light_spares, default 4)
            if self.has_item(r"bag of holding"):
                kw = self.item_kw(item["name"])
                bought = 0
                for _ in range(self.cfg.get("light_spares", 4)):
                    if self.state.get("copper", 0) < item["cp"] + 5:
                        break
                    b = self.use_item("buy", item["name"]) or ""
                    if not re.search(r"you buy|you now have|hands you|gives you", b, re.I):
                        break
                    self.state["copper"] = self.state.get("copper", 0) - item["cp"]
                    if "You put" not in self.cmd(f"put {kw} bag"):
                        break
                    bought += 1
                log.info("bagged %d spare %s", bought, item["name"])
                self.look_in_bag()
            self.coins()
            self.worn_count()
        return True

    def shopping_trip(self):
        """Every 30 minutes: if a known shop sells something we're missing and
        can afford, go there and buy it."""
        # under 2 return scrolls on the mainland: shop now, not in 30 minutes.
        # Landing at Blackmoor each visit, 4 scrolls went in 19 minutes (10:52-
        # 11:11 on 12-15) and it walked into the Sands with none: it rested there
        # after a win at 575/924, went for water 57 steps, and fled (211k)
        since = time.time() - getattr(self, "last_shop_trip", 0)
        here = (self.map.rooms.get(self.room) or {}).get("area")
        # ...and under 2 flying scrolls while down on the ground: shop before
        # the climb, not from the top of it
        low = since >= 120 and self.on_mainland() and here not in self.cfg.get("first_areas", []) \
            and (self.have(WANTS[1][1]) < 2 or (self.have(WANTS[2][1]) < 2 and here is not None
                                                and here not in self.cfg.get("rest_here_areas", [])))
        # ...and when a live round is short of its potions or its scroll
        low = low or (since >= 120 and self.on_mainland() and self.round_short())
        if since < 1800 and not low:
            return False
        self.last_shop_trip = time.time()
        # a fresh inventory first: right after a restart self.inv was empty, so a
        # bag of holding looked missing and the scroll trip of 14:34 on 11-17
        # went to Brilath's (#17015, bags) instead of the scroll shop (#17013)
        self.inventory()
        self.look_in_bag()
        miss = self.missing()
        # up in Ouranos (rest_here_areas) with a scroll of flying still in hand:
        # the shortfall of the 3 kept isn't worth the trip. Each climb used one,
        # so every 30-minute trip went down for it (05:00, 05:30, 06:01 on 12-18)
        # Nor is any other shortfall: only what has run out. One 3 cp lantern
        # (3 of the 4 kept) took it down at 20:40 on 12-18 and cost a 16 cp
        # scroll to come back; ten such climbs that day. Once down for something
        # that is out, shop_here buys every shortfall
        # ...unless a live round is short of what it needs to start: with 3 of
        # its 6 potions in hand none had "run out", every trip that began up
        # here bought nothing, and the round stood still (23:52 on 12-25 on)
        if (self.map.rooms.get(self.room) or {}).get("area") in self.cfg.get("rest_here_areas", []) \
                and self.have(WANTS[2][1]) >= 1 and not self.round_short():
            miss = [m for m in miss if m[1] != WANTS[2][1] and self.have(m[1]) == 0]
        # cure poison potions (16 cp) with ~110 cp carried: SHOP_RESERVE left
        # nothing to spend, though the bank held 9k (12-07)
        if any(pat == CURE_POISON for _, pat, _ in miss) \
                and self.state.get("copper", 0) < SHOP_RESERVE + 40:
            self.withdraw(SHOP_RESERVE + 100 - self.state.get("copper", 0))
        # return scrolls (23 cp) the same way: Blackmoor has a bank (Dracos) by
        # the scroll shop. Landing with 60 cp bought none at 16:32 on 12-12
        elif any(lab == WANTS[1][0] for lab, _, _ in miss) \
                and self.state.get("copper", 0) < SHOP_RESERVE + 23:
            self.withdraw(SHOP_RESERVE + 4 * 23 - self.state.get("copper", 0))
        # and scrolls of flying when none is left: enough for the three kept
        if any(pat == WANTS[2][1] for _, pat, _ in miss) and self.have(WANTS[2][1]) < 2 \
                and self.state.get("copper", 0) < SHOP_RESERVE + 3 * 16:
            self.withdraw(SHOP_RESERVE + 3 * 16 - self.state.get("copper", 0))
        # a live round's potions and scroll (seven potions of healing are 182 cp)
        if self.round_short() and self.state.get("copper", 0) < SHOP_RESERVE + 350:
            self.withdraw(SHOP_RESERVE + 450 - self.state.get("copper", 0))
        skip = self.__dict__.setdefault("shop_skip", {})

        def sells(rid):
            if time.time() - skip.get(rid, 0) < 1800:
                return False    # visited, bought nothing: its list is out of date
            shop = self.state.get("shops", {}).get(rid)
            purse = self.state.get("copper", 0)
            return bool(shop) and any(re.search(pat, i["name"], re.I)
                                      and i["cp"] <= purse - self.shop_reserve(pat)
                                      for _, pat, _ in miss for i in shop["items"])
        if not miss:
            return False
        if self.map.path_to(self.room, sells, self.level) is None:
            if self.round_short() and time.time() - getattr(self, "short_said", 0) > 900:
                self.short_said = time.time()
                log.info("shopping: a round is short (%s) but no shop on the map sells it for "
                         "the %d cp in hand", ", ".join("%d %s" % (n, lab) for lab, _, n in miss),
                         self.state.get("copper", 0))
            return self.scroll_voyage(miss, sells)
        if self.goto(sells, why="shopping"):
            bought = self.shop_here()
            if not bought:
                skip[self.room] = time.time()
            # still short of something another shop here sells: go on there now,
            # not in 30 minutes (by then it had walked home from Blackmoor)
            miss = self.missing()
            if miss and self.map.path_to(self.room, sells, self.level) is not None:
                self.last_shop_trip = 0
            return True
        return False

    def dock_reachable(self):
        """Can we walk to a known ferryman's dock from here? Not from below the
        one-way sewer drop, where the bot spends most of its time."""
        docks = {f.get("room") for f in self.state.get("fares", {}).values()
                 if f.get("room") in self.map.rooms}
        if not docks or not self.room or self.room not in self.map.rooms:
            return False
        goal = lambda rid: rid in docks
        return self.map.path_to(self.room, goal, self.level) is not None \
            or self.map.path_to(self.room, goal, self.level, loose=True) is not None

    def scroll_voyage(self, miss, sells):
        """Down to one return scroll (or none) and no walkable shop sells them: sail to one
        (Blackmoor's #17013, 23 cp). On 11-17 the one scroll went on a lizardman
        trip at 12:43; with none left the paid way back up from below the drop
        was gone, and it rested in the upper sewers for 70+ minutes, 0 kills,
        975 cp in its purse. One 50 cp fare buys 4 scrolls, 4 lizardmen (~45k
        xp); the walk home from Blackmoor is free."""
        if self.have(WANTS[1][1]) >= 2 or not any(lab == WANTS[1][0] for lab, _, _ in miss):
            return False
        if any(time.time() - f.get("taken_at", 0) < 120
               for f in self.state.get("fares", {}).values()):
            self.last_shop_trip = 0     # still aboard: shop as soon as we dock
            self.set_goal("is sailing to buy return scrolls")
            time.sleep(5)
            self.room = None
            self.localize()
            return True
        sellers = [rid for rid in self.state.get("shops", {}) if rid in self.map.rooms
                   and sells(rid)]
        fare_cp = min([f.get("copper", 50) for f in self.state.get("fares", {}).values()] or [50])
        if not sellers or self.state.get("copper", 0) < fare_cp + SHOP_RESERVE + 4 * 23:
            return False
        if not self.dock_reachable():
            self.last_shop_trip = time.time() - 1800 + 120   # under the drop: soon, not in 30 min
            return False
        for rid in sellers:
            area = (self.map.rooms[rid].get("area") or "").lower()
            dest = next((d for d in self.state.get("fares", {}) if d.lower() in area), None)
            if dest and self.try_voyage(dest=dest, keep=SHOP_RESERVE + 4 * 23):
                log.info("scroll trip: sailed to %s for return scrolls", dest)
                self.last_shop_trip = 0     # buy on landing
                return True
        return False

    def look_in_bag(self):
        """Contents of our bag of holding (self.bag); [] if we have none."""
        self.bag = []
        self.bag_n = {}
        if not self.has_item(r"bag of holding"):
            return self.bag
        t = self.cmd("look in bag", expect=r"\(carried\)|is empty|contains|:")
        for l in PROMPT_RE.sub("", t).split("\n")[1:]:
            s = l.strip()
            if s and not s.startswith(("Weight", "Nothing")):
                name = re.sub(r"\s*\(\d+\)$", "", s)
                self.bag.append(name)
                n = re.search(r"\((\d+)\)$", s)
                self.bag_n[name] = self.bag_n.get(name, 0) + (int(n.group(1)) if n else 1)
        return self.bag

    def stow(self):
        """Inventory holds 5 items: keep scrolls in the bag of holding (food and
        potions stay out, where eating and quaffing find them)."""
        if not self.has_item(r"bag of holding"):
            return
        kept_return = False
        for it in list(getattr(self, "inv", [])):
            if POTION_ITEM.search(it) and self.kept_out(it):
                continue    # a round's healing potions: all in hand, for the fight
            if POTION_ITEM.search(it) and getattr(self, "inv_n", {}).get(it, 1) > 1:
                # 12-02: two potions of evolving + bag + scroll + food filled all
                # 5 slots and corpse coins were left behind; one potion stays out
                kw = self.state.get("item_kw", {}).get(it, self.item_kw(it))
                for _ in range(min(self.inv_n[it] - 1, 5)):
                    if "You put" not in self.cmd(f"put {kw} bag"):
                        break
                continue
            if self.is_food(it) and getattr(self, "inv_n", {}).get(it, 1) > 2:
                # 12-07: six iron rations (one per slot) + bag filled 7 of 8, and
                # the cure poison potions wouldn't fit. Two stay out; hunger
                # fetches the rest from the bag
                kw = self.state.get("item_kw", {}).get(it, self.item_kw(it))
                for _ in range(min(self.inv_n[it] - 2, 6)):
                    if "You put" not in self.cmd(f"put {kw} bag"):
                        break
                continue
            if LIGHT_ITEM.search(it):
                # spare lights go in the bag (light_trip takes them out, even in
                # the dark). 04:29 on 12-15: three hooded lanterns and two black
                # keys filled 8 of 8, and three of four return scrolls couldn't
                # be bought ("You can't carry that many items")
                kw = self.state.get("item_kw", {}).get(it, self.item_kw(it))
                for _ in range(min(getattr(self, "inv_n", {}).get(it, 1), 6)):
                    if "You put" not in self.cmd(f"put {kw} bag"):
                        break
                continue
            if not re.search(r"scroll", it, re.I):
                continue
            kw = self.state.get("item_kw", {}).get(it, self.item_kw(it))
            # one scroll of return stays in hand: at 16:11 on 11-17 it fled a
            # long snake, spent ~6 s on look/inventory/look in bag/get, the snake
            # followed, and the recite became "You recall from combat! You lose
            # 151900 exps" (on top of the 45,570 flee)
            n = getattr(self, "inv_n", {}).get(it, 1)
            puts = n - 1 if re.search(WANTS[1][1], it, re.I) else 5
            if re.search(WANTS[1][1], it, re.I):
                # "(Magical) a scroll of return" and "a scroll of return" are two
                # names: each kept one out, holding 2 of 10 slots (12-09)
                if kept_return:
                    puts = n
                kept_return = True
            for _ in range(min(puts, 5)):  # one per put: a stack of 2 needs two
                if "You put" not in self.cmd(f"put {kw} bag"):
                    break
        self.inventory()
        self.look_in_bag()
        if not any(re.search(WANTS[1][1], i, re.I) for i in self.inv) \
                and any(re.search(WANTS[1][1], i, re.I) for i in self.bag):
            self.fetch(WANTS[1][1])     # the one in hand

    def scroll_landed(self):
        """Bookkeeping after a scroll of return took us out (recite_return and
        fight_loop's scroll at once after a flee)."""
        self.used_one(WANTS[1][1])
        # a hunt ends at the area's edge: after a scroll that landed us,
        # "hunted while nearly dead" read 2 more and prayed at Blackmoor
        # (17:01 on 12-15, 61/841)
        self.recalled_at = time.time()
        # a scroll ends a visit: MAINLAND_FLEES counts flees per visit, as it
        # did when every scroll landed at home and ended the stay. fight_loop's
        # own scroll skipped this, so three one-flee lamia visits (01:15-01:21
        # on 12-16) ended the stay as "3 flees" and rested 45 minutes
        if self.state.get("stay_start"):
            self.state["stay_flees"] = 0
            self.state["stay_flee_seen"] = self.state.get("last_flee", 0)

    def used_one(self, pat):
        """One carried item matching pat was used up (a scroll read): take it
        off self.inv so have() doesn't count it until the next inventory."""
        inv = getattr(self, "inv", [])
        n = getattr(self, "inv_n", {})
        hit = next((i for i in inv if re.search(pat, i, re.I)), None)
        if not hit:
            return
        c = n.get(hit, inv.count(hit))
        if hit in n and c > 1:
            n[hit] = c - 1
        else:
            inv.remove(hit)
            if hit not in inv:
                n.pop(hit, None)

    def fetch(self, pat):
        """Name of a carried item matching pat, taking it out of the bag if
        that's where it is; None if we have none."""
        items, _ = self.inventory()
        hit = next((i for i in items if re.search(pat, i, re.I)), None)
        if hit:
            return hit
        hit = next((i for i in self.look_in_bag() if re.search(pat, i, re.I)), None)
        if hit:
            for kw in self.item_kws(hit):
                if "You get" in self.cmd(f"get {kw} bag"):
                    self.inventory()
                    # the bag listing goes stale too: one scroll in hand plus
                    # the one just taken still counted from the bag made have()
                    # 2, so the under-2 shopping gate stayed quiet and the bot
                    # went into the Sands with none (16:07 on 12-15)
                    self.look_in_bag()
                    return hit
        return None

    def mark_trapdoor(self, prev):
        """We meant to be in `prev` but are somewhere closed: `prev` moved us
        there (the Garden's grassy knoll #5512, "winds of change", drops you
        into the Fields of the Jihad at #5656: a prayer at 20:18 on 11-30).
        Close `prev` as long as where it leads."""
        here = self.map.rooms.get(self.room)
        r = self.map.rooms.get(prev)
        if not here or not r or prev == self.room:
            return
        until = here.get("avoid_until", 0)
        if until >= self.level and r.get("avoid_until", 0) < until:
            r["avoid_until"] = until
            r["danger_level"] = max(r.get("danger_level", 0), until)
            if here.get("avoid_hit"):
                r["avoid_hit"] = here["avoid_hit"]
            log.warning("#%s put us in closed #%s: shut it until L%d too", prev, self.room, until)

    def leave_closed_range(self):
        """A range closed while we were in it (L21: the rat queen's rooms
        reopened, failed, and were closed again with us at #4583): every
        neighbour is impassable, so nothing else can path out. Recall first:
        the only walk out of the mastermind rooms passes Queen Triara (#4580),
        who took 185 hp the one time we tried. Walk only if prayer isn't ready."""
        here = self.map.rooms.get(self.room)
        if not here or here.get("avoid_until", 0) < self.level:
            return False
        if self.recite_return("inside a closed range") \
                or self.supplicate_recall("inside a closed range"):
            return True
        path = self.map.path_to(self.room, lambda rid: self.map.rooms[rid].get(
            "avoid_until", 0) < self.level, self.level, escape=True)
        if not path:
            return False
        log.info("inside a closed range: leaving, %d steps to #%s", len(path), path[-1][1])
        self.set_goal("is leaving a closed area")
        self.walk(path, stop_for_mobs=False)
        return True

    def recite_return(self, why):
        """Read a scroll of return/recall: back to the recall point."""
        # already at the recall point: a scroll does nothing there ("Nothing
        # seems to happen..."), and two were wasted that way on 11-14 (23 cp each)
        if self.room and self.room == self.state.get("recall_room"):
            return False
        # a no-recall room (#90691, where the lower-sewer drop lands: five
        # recites there all said "Nothing seems to happen...", every one
        # elsewhere worked; 11-18 it prayed twice because of it): step out first
        norec = set(self.state.setdefault("norecall", []))
        if self.room in norec and not self.fighting:
            path = self.map.path_to(self.room, lambda rid: rid not in norec, self.level + 5)
            if time.time() < getattr(self, "norec_stuck_until", 0):
                return False
            if path and len(path) <= 4:
                log.info("#%s is a no-recall room: %d steps to #%s before reciting",
                         self.room, len(path), path[-1][1])
                self.walk(path, stop_for_mobs=False)
            if self.room in norec:
                # the step out was refused (#21010 shut to L31 beside #21012):
                # from 07:55 to 08:04 on 11-28 this retried four times a second
                log.info("still in no-recall #%s: not reciting for 10 minutes", self.room)
                self.norec_stuck_until = time.time() + 600
                return False
        scroll = self.fetch(WANTS[1][1])
        if not scroll:
            # "You are carrying(4/5): Nothing." (mental state ~-90, 16:49 on
            # 11-17): the scroll was there but unlisted, and it prayed instead
            # (~450 favor). Ask for it by name before giving up
            inv = PROMPT_RE.sub("", self.cmd("inventory", expect=r"carrying"))
            m = re.search(r"carrying\((\d+)/\d+\)", inv)
            listed = len([l for l in inv.split("\n")[1:] if l.strip()
                          and not l.strip().startswith(("Weight", "Nothing"))])
            if not m or int(m.group(1)) <= listed:
                return False
            self.cmd("get return bag")
            scroll = "return"
            log.info("inventory hides items (%s carried, %d listed): reciting by name",
                     m.group(1), listed)
        before = self.room
        # attacked again before the recite (a pursuer arrived): reciting in
        # combat costs 151,900 xp, a flee 45,570, so flee first (twice at most)
        fled_raw = None
        for _ in range(2):
            if not self.fighting:
                break
            raw = self.cmd("flee", timeout=4, expect=FLEE_EXPECT) or ""
            ft = PROMPT_RE.sub("", raw).strip()
            log.info("in combat before reciting (%s): flee -> %s", why, ft[:80].replace("\n", " / "))
            self.room = None
            if "You flee" in raw:
                fled_raw = raw
        # read straight after a flee, the hunter one room back can arrive first:
        # at 22:13 on 12-12 the lamia (3,000 hp, hunts) came in 0.6 s after the
        # flee and the scroll cost 676,900 (recall from combat) on top of three
        # flees. One more room first (as fight_loop does), and no scroll if caught
        if fled_raw is not None:
            stepped = self.step_away(fled_raw, before)
            if self.fighting or stepped is None:
                log.info("caught after the flee before reciting (%s): no scroll in combat", why)
                self.room = None
                return False
        t = PROMPT_RE.sub("", self.use_item("recite", scroll) or "").strip()
        for _ in range(2):
            # a bad mental state fumbles it: "You go to reach for it, but pick
            # your nose instead." (12:13 on 11-18, then a prayer). Try again
            if "pick your nose" not in t and "reach for it" not in t:
                break
            time.sleep(1)
            t = PROMPT_RE.sub("", self.use_item("recite", scroll) or "").strip()
        log.info("recite %s (%s): %s", scroll, why, t.replace("\n", " / ")[:120])
        self.room = None
        self.localize()
        # "For some strange reason... nothing happens." (a no-recall room) is no
        # recall: at #5631 on 11-27 the room before was unset, so the failed
        # recite made #5631 the recall point
        if self.room is not None and self.room != before \
                and not re.search(r"nothing (?:seems to )?happens", t, re.I):
            self.state["recall_room"] = self.room
            if self.cfg.get("recall_point") == 2 and self.room == HOME_ROOM:
                self.state.pop("recall_point_set", None)    # reset under us: set it again
            self.scroll_landed()
            return True
        if "strange reason" in t and self.room and self.room not in self.state.setdefault("norecall", []):
            self.state["norecall"].append(self.room)
            log.info("#%s marked no-recall (%s)", self.room, t[:60])
        # "Nothing seems to happen..." is also a plain failed recite: at 04:02 on
        # 11-18 one failed at #90691 below the drop, that became the "recall
        # point", and the prayer was skipped as pointless. Learn it from this
        # only while no recall point is known; otherwise read again once
        if "Nothing seems to happen" in t and before:
            if not self.state.get("recall_room"):
                self.state["recall_room"] = before
                return False
            # twice in one room: it's a no-recall room
            fails = self.__dict__.setdefault("recite_fails", {})
            fails[before] = fails.get(before, 0) + 1
            if fails[before] >= 2 and before not in self.state.setdefault("norecall", []):
                self.state["norecall"].append(before)
                log.info("#%s marked no-recall (recites fail there)", before)
            if not getattr(self, "recite_retry", False):
                self.recite_retry = True
                try:
                    return self.recite_return(why + ", again")
                finally:
                    self.recite_retry = False
        return False

    def collect_conjured(self, t):
        """Hilorex conjures food onto the floor ('a good berry suddenly appears.')."""
        m = re.search(r"gives you (.+?)\.", t)
        if m:
            return m.group(1)
        m = re.search(r"^(.+?) suddenly appears", t, re.M)
        if not m:
            if "enough copper" in t:
                log.info("no copper for food")
                self.state["copper"] = 0    # score re-checks; kills bring coins
                # a death leaves the coins in the corpse: draw some from the bank
                if self.state.get("bank_cp", 0) > 0 and not getattr(self, "fetching_coins", False):
                    self.fetching_coins = True
                    try:
                        self.withdraw(BANK_KEEP)
                    finally:
                        self.fetching_coins = False
            return None
        name = m.group(1)
        if self.use_item("get", name) is None:
            return None
        self.inventory()
        return name

    def is_food(self, name):
        # FOOD_ITEM's "roll" is in every scroll: at 10:05 on 12-25 a scroll of
        # detect invisibility came out of the bag to be nibbled
        if re.search(r"\bscroll\b|\bpotion\b", name, re.I):
            return False
        known = self.state.setdefault("edible", {})
        if time.time() - getattr(self, "food_skip", {}).get(name, 0) < 600:
            return False
        if name in known:
            return known[name]
        return bool(FOOD_ITEM.search(name))

    def pick_food(self, items):
        """Something to eat from inventory: known/likely food first, then any
        item not yet tried (the game refuses non-food, so trying is harmless)."""
        known = self.state.setdefault("edible", {})
        food = next((i for i in items if self.is_food(i)), None)
        if food or self.hallucinating():
            # hallucinating, the inventory shows made-up things ("(Glowing) IT",
            # "your gravestone"): it tried eating those for an hour on 11-10
            return food
        return next((i for i in items if i not in known and not POTION_ITEM.search(i)
                     and not re.search(r"key|scroll|wand|staff|sword|axe|dagger|spear|mace|"
                                       r"\(Magical\)|pieces of", i, re.I)), None)

    def food_known(self):
        return self.map.path_to(self.room, self.is_food_room, self.survival_level(),
                                loose=True) is not None

    def floor_food(self, rid):
        """Food lying in the room (Hilorex's leftovers pile up on his floor)."""
        for t in self.map.rooms[rid]["things"]:
            m = FLOOR_FOOD.search(t)
            if m and " is here" in t:
                return m.group(0).lower()
        return None

    def shop_food(self, rid):
        """The cheapest food this room's shop sells that we can afford, or None."""
        shop = self.state.get("shops", {}).get(rid)
        if shop and time.time() - shop.get("shut", 0) < 3600:
            return None     # nobody served us here lately (the keeper is away)
        money = self.state.get("copper", 0)
        items = [i for i in (shop or {}).get("items", [])
                 if SHOP_FOOD.search(i["name"]) and not re.search(r"scroll|potion", i["name"], re.I)
                 and i["cp"] <= money]
        return min(items, key=lambda i: i["cp"])["name"] if items else None

    def is_food_room(self, rid):
        if self.floor_food(rid) or self.shop_food(rid):
            return True
        if self.state.get("copper", 1) < 1:
            return False    # Hilorex charges a copper
        return any("Avatar of" in t and "Hilorex" in t for t in self.map.rooms[rid]["things"])

    def forage(self):
        """Explore toward the nearest unexplored exit, fighting only when attacked."""
        here = self.map.frontier(self.room, self.level)
        if here:
            d = random.choice(here)
            log.info("foraging: exploring %s", d)
            self.move(d)
            if self.fighting:
                self.fight_loop(None)
            return True
        path = self.map.path_to(self.room, lambda rid: bool(self.map.frontier(rid, self.level)),
                                self.level)
        if path:
            log.info("foraging: %d steps to unexplored exit", len(path))
            self.walk(path, stop_for_mobs=False, urgent=True)
            return True
        # sealed in (e.g. a hidden door shut behind us): find the way out
        return self.unstick() or self.escape_trap() or self.search_hidden()

    def climb_skill(self):
        return self.state.get("skills", {}).get("climb", 0)

    def mark_pit(self, rid):
        """rid is only left by climbing (SMAUG: fails unless a d100 roll is under
        the climb skill). Until climb is decent, don't walk into it again."""
        if rid is None or self.climb_skill() >= 50:
            return
        for src, r in self.map.rooms.items():
            for d, t in r["exits"].items():
                if t == rid and src != rid and d not in r["blocked"]:
                    r["blocked"][d] = {"why": "pit: needs climb", "level": self.level}
                    log.info("pit #%s: not entering it from #%s %s again", rid, src, d)

    def take_flight(self, tries=6):
        """Pits hide a scroll of flying, and flying gets past any climb: search
        for it, pick it up and recite it. True if the recite worked. At most one
        go per room every 10 minutes."""
        key = (self.room, int(time.time() // 600))
        if getattr(self, "flight_tried", None) == key:
            return False
        self.flight_tried = key
        # any scroll but return or identify: "scroll" alone matched the scroll of
        # return, and "recite scroll" read it out of pit #90629 (05:44 on 11-20)
        def odd_scrolls(t):
            return [l.strip() for l in PROMPT_RE.sub("", t or "").split("\n")
                    if re.search(r"\bscroll\b", l, re.I)
                    and not re.search(r"return|identify|carrying", l, re.I)]
        if self.fetch(WANTS[2][1]):
            pass    # bought one: no need to hunt for the hidden one
        elif not odd_scrolls(self.cmd("inventory")):
            for _ in range(tries):
                # hidden: search (skill-based) until it turns up, then pick it up
                t = self.cmd("search", timeout=12, expect=r"You find|find nothing|What\?")
                log.info("search in #%s: %s", self.room,
                         PROMPT_RE.sub("", t).strip().split("\n")[-1][:80])
                g = self.cmd("get scroll")
                if "You get" in g and not re.search(r"return|identify", g, re.I):
                    break
            else:
                return False
        here = self.room
        r = self.map.rooms[here]
        out = None
        if re.search(r"prevents? magic|no magic", r["desc"], re.I):
            # magic fails in here: read it next door, then come back
            out = next((d for d, t in r["exits"].items()
                        if t not in (None, "X", here) and d not in r["blocked"]), None)
            if out and not self.move(out):
                out = None
        fly = next((i for i in self.inv if re.search(WANTS[2][1], i, re.I)), None)
        if not fly:
            odd = odd_scrolls(self.cmd("inventory"))
            fly = re.sub(r"^\(\w+\)\s*", "", odd[0]) if odd else None
        if not fly:
            log.info("pit #%s: no flying scroll found", self.room)
            return False
        t = PROMPT_RE.sub("", self.use_item("recite", fly) or "").strip()
        log.info("recite scroll in #%s: %s", self.room, t.replace("\n", " / ")[:120])
        if out and self.room != here:
            self.move(REV[out])
        return bool(re.search(r"you recite|rise|float|fly|soar", t, re.I))

    def escape_by_air(self):
        """Sealed in (a one-way drop): fly out up a shaft a climb failed on
        before (state.json -> climbs), using the scroll hidden at its foot."""
        climbs = self.state.get("climbs", {})
        if not climbs or self.map.path_to(self.room, self.is_trainer, self.level) is not None:
            return False    # not sealed in: the rest of the world is still reachable
        if time.time() - getattr(self, "last_air", 0) < 600:
            return False
        # pit marks keep us out of the shaft rooms, so head for a room next to one
        def beside(rid):
            return any(t in climbs and t != rid for t in self.map.rooms[rid]["exits"].values())
        if self.room not in climbs:
            path = self.map.path_to(self.room, beside, self.level)
            if path is None:
                return False
            self.last_air = time.time()
            log.info("sealed in: %d steps to a shaft", len(path) + 1)
            if path and not self.walk(path, stop_for_mobs=False, urgent=True):
                return True
            r = self.map.rooms[self.room]
            d = next(d for d, t in r["exits"].items() if t in climbs and t != self.room)
            if not self.move(d):
                return True
        self.last_air = time.time()
        if self.take_flight(tries=20):
            self.move(climbs[self.room])
        return True

    def trapped(self):
        """Every way out of this room is blocked or just drops us back here."""
        r = self.map.rooms[self.room]
        exits = [d for d, t in r["exits"].items() if t != "X"]
        return bool(exits) and all(d in r["blocked"] or r["exits"][d] == self.room
                                   for d in exits)

    def escape_trap(self):
        """Every exit from here is marked blocked (e.g. a pit whose climb out
        failed once): the blocks may be bad luck, so keep trying them."""
        r = self.map.rooms[self.room]
        exits = [d for d, t in r["exits"].items() if t != "X"]
        if not self.trapped():
            return False
        if self.hp < self.maxhp * 0.6:
            return False    # failed climbs hurt; rest first
        flying = self.take_flight()
        if not flying and self.climb_skill() == 0 \
                and time.time() - getattr(self, "last_escape", 0) < 1800:
            return False    # hopeless at 0% climb; try now and then only
        self.last_escape = time.time()
        for d in exits:
            log.info("trapped in #%s: retrying blocked exit %s", self.room, d)
            r["blocked"].pop(d, None)
            if self.move(d):
                return True
        return False

    def escape_pocket(self):
        """Few rooms reachable and one has a blocked exit back to a known room
        (lag, a guard who has moved on): go and retry it. A "no response" block
        on #2202 northeast, five rooms up from the Myrlith pier, left the pier
        reachable and nothing else, and escape_trap only looks at this room."""
        if time.time() - getattr(self, "last_pocket", 0) < 1800:
            return False
        seen = []
        self.map.path_to(self.room, lambda rid: seen.append(rid) and False, self.level)
        if len(seen) >= 100:
            return False
        self.last_pocket = time.time()
        stuck = {self.room} | set(seen)
        for rid in [self.room] + seen:
            r = self.map.rooms[rid]
            for d, b in list(r["blocked"].items()):
                t = r["exits"].get(d)
                if t in self.map.rooms and t not in stuck and "drop" not in b["why"] \
                        and "closed range" not in b["why"] and "closed_exits" not in b["why"]:
                    path = self.map.path_to(self.room, lambda x: x == rid, self.level)
                    if path is None:
                        continue
                    log.info("shut in %d rooms: retrying blocked exit %s from #%s (%s)",
                             len(stuck), d, rid, b["why"])
                    self.walk(path)
                    if self.room != rid:
                        return True
                    r["blocked"].pop(d, None)
                    self.move(d)
                    return True
        return False

    def hidden_dirs(self, rid, every=False):
        """Directions worth a `search <dir>` in rid: ones its description
        mentions but that aren't listed exits; every: then all the others."""
        r = self.map.rooms[rid]
        missing = [d for d in DIRS if r["exits"].get(d) in (None, "X")]
        # hints may be in the room lines too ("a wind current ... from the east")
        text = r["desc"] + "\n" + "\n".join(r["things"])
        named = [d for d in missing if re.search(rf"\b{d}\b", text, re.I)]
        return named + [d for d in missing if d not in named] if every else named

    def hidden_doors(self):
        """vnum -> {dir: True}: doors a search has revealed. They hide again
        when the area resets, so they're never written off as walls."""
        return self.state.setdefault("hidden_doors", {})

    def open_hidden(self, rid, d):
        """d from rid is a known hidden door that has shut and hidden again:
        search it back out and open it. True if it's open now."""
        if d not in self.hidden_doors().get(rid, {}):
            return False
        for _ in range(4):      # search is a skill roll
            t = self.cmd(f"search {d}", timeout=12, expect=r"You find|reveals|What\?")
            if "reveals" in t:
                break
        else:
            log.info("hidden door %s in #%s: not found this time", d, rid)
            return False
        o = self.cmd(f"open {d}").lower()
        log.info("hidden door %s in #%s: found and opened", d, rid)
        return "locked" not in o

    def search_here(self, every=False):
        """`search <dir>` this room for a secret exit: the directions its text
        hints at (every: all exitless ones). At most SEARCH_PASSES times a room.
        True if something was found."""
        counts = self.state.setdefault("searched", {})   # vnum -> times searched
        rid = self.room
        dirs = self.hidden_dirs(rid, every=every)
        if not dirs or counts.get(rid, 0) >= SEARCH_PASSES:
            return False
        counts[rid] = counts.get(rid, 0) + 1
        self.last_search = time.time()
        for d in dirs:
            t = self.cmd(f"search {d}", timeout=12, expect=r"You find|reveals|What\?")
            if re.search(r"reveals|You find (?!nothing)", t):
                log.info("search %s in #%s: %s", d, rid,
                         PROMPT_RE.sub("", t).strip().replace("\n", " / ")[:120])
                self.hidden_doors().setdefault(rid, {})[d] = True
                r = self.map.rooms[rid]
                if r["exits"].get(d) == "X":
                    r["exits"][d] = None     # new frontier
                r["blocked"].pop(d, None)
                # a revealed door is still shut (and not in `exits`): walking
                # at it says "cannot go that way", so open it and go now
                self.cmd(f"open {d}")
                self.move(d)
                self.save()
                return True
        log.info("searched #%s for hidden exits: nothing (%d)", rid, counts[rid])
        return False

    def search_hidden(self):
        """Search only with a reason, or while waiting anyway: here, for hinted
        directions, while resting for mobs to respawn; or, sealed in (no way
        back to a trainer), the least-searched reachable room, every direction.
        Either way one room per SEARCH_GAP seconds, SEARCH_PASSES times a room."""
        if time.time() - getattr(self, "last_search", 0) < SEARCH_GAP:
            return False
        sealed = self.map.path_to(self.room, self.is_trainer, self.level) is None
        if not sealed:
            self.search_here()
            return False    # carry on waiting
        counts = self.state.setdefault("searched", {})
        path = self.map.path_to(
            self.room, lambda rid: counts.get(rid, 0) < SEARCH_PASSES
            and bool(self.hidden_dirs(rid, every=True)), self.level)
        if path is None:
            return False
        if path and not self.walk(path, stop_for_mobs=False, urgent=True):
            return True
        self.search_here(every=True)
        return True

    def unstick(self):
        """Nothing reachable to explore, but the map may just be wrong: look-alike
        rooms merged into a dead end. Re-walk unverified exits, then wander."""
        checked = self.__dict__.setdefault("checked_exits", set())
        if len(self.map.rooms) != getattr(self, "rooms_at_wander", 0):
            self.rooms_at_wander = len(self.map.rooms)
            self.wandered = 0   # found something new: wandering is worth it again
        def unverified(rid):
            # not in rooms bordering a closed or deadly room: "A Grassy Knoll"
            # #5512 (Garden) has a look-alike, #5656 in the Fields of the Jihad
            # (shut through L34), and checking its assumed east exit at 00:47 on
            # 11-28 walked into the shade's fields: death 66
            r = self.map.rooms[rid]
            if any(t in self.map.rooms and (self.map.rooms[t]["danger_level"] >= self.level
                                            or self.map.rooms[t].get("avoid_until", 0) >= self.level)
                   for t in r["exits"].values()):
                return False
            return any((rid, d) not in checked for d in r["assumed"])
        path = self.map.path_to(self.room, unverified, self.level)
        if path:
            log.info("unstick: %d steps to an unverified exit", len(path))
            self.walk(path, stop_for_mobs=False, urgent=True)
            return True
        if path == []:
            r = self.map.rooms[self.room]
            d = next(d for d in r["assumed"] if (self.room, d) not in checked)
            checked.add((self.room, d))
            log.info("unstick: checking unverified exit %s from #%s", d, self.room)
            self.move(d)
            return True
        if self.wandered < 40 and not self.trapped():   # wandering a pit just means falling
            r = self.map.rooms[self.room]
            # never into rooms known for killing us
            dirs = [d for d, t in r["exits"].items() if t != "X" and d not in r["blocked"]
                    and (t not in self.map.rooms
                         or self.map.rooms[t]["danger_level"] < self.level)]
            if dirs:
                self.wandered += 1
                d = random.choice(dirs)
                log.info("unstick: wandering %s from #%s", d, self.room)
                self.room = None    # don't trust the map here: re-identify
                self.cmd(d, timeout=5, expect=MOVE_RESULT)
                self.localize()
                return True
        return False

    def eat_scraps(self):
        """SMAUG body parts (hearts, legs, ears...) are edible."""
        for t in self.map.rooms[self.room]["things"]:
            m = SCRAP.search(t)
            if not m:
                continue
            kw = m.group(1).lower()
            g = self.cmd(f"get {kw}")
            if "You get" not in g:
                continue
            e = self.cmd(f"eat {kw}")
            log.info("ate scrap %s: %s", kw, PROMPT_RE.sub("", e).strip()[:60])
            if "You eat" in e or "you eat" in e.lower():
                self.hungry = self.starving = False
                return True
            self.cmd(f"drop {kw}")
        return False

    BLIND_FOODS = ("apple", "pear", "bread", "fig", "herring", "honeycomb", "berry",
                   "steak", "haggis", "meat", "ration", "melon")

    def eat_blind(self):
        """Eat by keyword without seeing the item (dark room); the bag next. The
        keyword eaten, or None."""
        def ate(t):
            return bool(re.search(r"you enjoy|you eat|too full|you are full", t or "", re.I))
        for k in self.BLIND_FOODS:
            if ate(self.cmd(f"eat {k}")):
                return k
        # the bag itself may be unlisted in the dark: try it anyway
        for k in self.BLIND_FOODS:
            g = self.cmd(f"get {k} bag")
            if "can't carry that many" in g:
                self.stow()
                g = self.cmd(f"get {k} bag")
            if "You get" in g and ate(self.cmd(f"eat {k}")):
                return k
        return None

    def handle_hunger(self):
        """Eat something. Leaves self.hungry set if no food could be found, so
        step() goes foraging; score re-checks hunger every few minutes."""
        n, cap = self.inventory()[1]
        if n >= cap - 1:
            self.manage_inventory()     # food we're given or buy must fit
        if self.eat_scraps():
            return
        # broke (a death leaves the coins in the corpse): Hilorex and the shops
        # want coin, and without any no food counts as known, so it wandered
        if self.state.get("copper", 0) < 5 and self.state.get("bank_cp", 0) > 0 \
                and not self.pick_food(self.inventory()[0]):
            self.withdraw(BANK_KEEP)
        if time.time() - getattr(self, "last_food_try", 0) < 60 and not self.food_known():
            return
        self.last_food_try = time.time()
        items, (n, cap) = self.inventory()
        food = self.pick_food(items)
        # food in the bag (put there to free a slot for a light): get it out.
        # At 12:3x on 11-18 it starved beside a herring and a honeycomb in the bag
        if not food and self.has_item(r"bag of holding"):
            bagged = next((i for i in self.look_in_bag() if self.is_food(i)), None)
            if bagged:
                if n >= cap:
                    self.stow()
                food = self.fetch(re.escape(bagged))
                if food:
                    log.info("food from the bag: %s", food)
        # and room for food we pick up: three scrolls and a vial filled the 5
        # slots, and "get pear" said "you can't carry that many items"
        # in the dark (a lantern burned out below the drop) only magical items
        # are listed, in the inventory and the bag: twice on 11-18 (21:10, 22:00)
        # it read a scroll out for "no food known" and ate a pear right after.
        # Eat blind, from the pack and then from the bag
        if not food and (n > len(items) or "light" in getattr(self, "empty_slots", set())):
            food = self.eat_blind()
            if food:
                log.info("ate blind in the dark: %s", food)
                self.refresh_score()
                return
        if not food and n >= cap:
            self.stow()
        if not food:
            self.roam_trip_home(self.is_food_room, "food")
        if not food and self.goto(self.is_food_room, why="food"):
            kw = self.floor_food(self.room)
            if kw and "You get" in self.cmd(f"get {kw}"):
                food = kw
            # a shop's food: starving in Arravale beside a 1 cp apple stall, it
            # only knew of floor food and Hilorex (a voyage away)
            sold = self.shop_food(self.room)
            if not food and sold:
                # six, not two: two carrots at 17:02 on 11-30 left it STARVING by
                # 17:12 (a carrot fills little; hunger drains 1 per 2 ticks)
                # by every word of its name ("A standard ration", 8 cp, bought
                # iron rations by one keyword), and no more than FOOD_SPEND: one
                # ration fills it ("too full" at the second)
                self.coins()
                purse = self.state.get("copper", 0)
                for _ in range(6):
                    t = self.buy_exact(sold) or ""
                    log.info("buy %s for food: %s", sold,
                             PROMPT_RE.sub("", t).strip().split("\n")[0][:80])
                    if "can't do that here" in t.lower():
                        self.state["shops"][self.room]["shut"] = time.time()
                        break
                    if re.search(r"afford|enough (?:money|coins)|can't carry|"
                                 r"have no room|carry that many", t.lower()) or not t:
                        break
                    self.coins()
                    if purse - self.state.get("copper", 0) >= FOOD_SPEND:
                        break
                self.coins()
                food = self.pick_food(self.inventory()[0]) or (
                    sold if self.hallucinating() else None)
            if not food:
                t = self.cmd("say I need food", timeout=6,
                             expect=r"gives you|suddenly appears|copper")
                food = self.collect_conjured(t)
                if not food:
                    log.info("Hilorex gave no food: %s", PROMPT_RE.sub("", t).strip()[:80])
        if not food:
            log.info("hungry but no food known from #%s", self.room)
            return
        # a potion round live: one short of what read "You are full." the last
        # time (FOOD_BLOCK: at the brim the potions are refused)
        most, eaten, first = 6, 0, food
        if any(self.round_live(r) and r.get("potion_heal") for r in self.cfg.get("rounds", [])):
            most = max(1, min(6, self.state.get("full_after", {}).get(food, 7) - 1))
        for _ in range(most):
            t = self.use_item("eat", food)
            if t is None or "do not have that" in t.lower():
                # hallucinated, or unlisted in the dark / under a bad mental
                # state: skip it for 10 minutes, not for good. Marked inedible
                # for good, apples, bread, haggis, rations ... all were by 11-18
                if SHOP_FOOD.search(food):
                    self.__dict__.setdefault("food_skip", {})[food] = time.time()
                else:
                    self.state.setdefault("edible", {})[food] = False
                break
            low = t.lower()
            nib = re.search(r"try to nibble on (.+?)\.\.\.", t)
            edible = not (re.search(r"not edible|can't eat|cannot eat|isn't edible|"
                                    r"that's not food", low)
                          or (nib and nib.group(1).lower() in food.lower()))
            self.state.setdefault("edible", {})[food] = edible
            log.info("eat %s: %s", food, PROMPT_RE.sub("", t).strip().split("\n")[0][:60])
            eaten += 1 if re.search(r"^(?:<[^>]*>\s*)*You eat ", t, re.M) else 0
            if "too full" in low or "you are full" in low:
                if "you are full" in low and eaten > 1 and food == first:
                    self.state.setdefault("full_after", {})[first] = eaten
                break
            items, _ = self.inventory()
            food = self.pick_food(items)
            if not food:
                break
        self.refresh_score()

    def is_trainer(self, rid):
        r = self.map.rooms[rid]
        return r["name"] == "Training Room" or any(
            re.search(r"skills master|guildmaster", t, re.I) for t in r["things"])

    def handle_practice(self):
        self.refresh_score()
        # the list reads the same anywhere: with every skill at the trainer's
        # cap or past it he has nothing to teach ("I've taught you everything I
        # can" x 24 on each visit since L51), and from Ouranos the walk down
        # costs a scroll of flying to undo
        if not (self.room in self.map.rooms and self.is_trainer(self.room)):
            t = self.cmd("practice", timeout=5, expect=r"practice sessions")
            skills = {m.group(1).strip(): int(m.group(2))
                      for m in re.finditer(r"([a-z][a-z ]+?)\s+(\d+)%", t)}
            if skills and not any(v < PRACTICE_CAP for k, v in skills.items()
                                  if k not in NO_PRACTICE):
                self.state["skills"] = skills
                self.leveled = False
                log.info("practice: no skill under the trainer's %d%%; no trip", PRACTICE_CAP)
                return
        if not self.goto(self.is_trainer, why="practice"):
            return
        self.leveled = False
        t = self.cmd("practice", timeout=5, expect=r"practice sessions")
        skills = {m.group(1).strip(): int(m.group(2))
                  for m in re.finditer(r"([a-z][a-z ]+?)\s+(\d+)%", t)}
        self.state["skills"] = skills
        m = re.search(r"You have (\d+) practice", t)
        self.pracs = int(m.group(1)) if m else 0
        order = list(PRACTICE_ORDER)
        if not self.weapon:
            self.worn_count()   # at startup the equipment isn't read yet (11-29)
        wsk = self.weapon_skill()
        if wsk:
            # the quill pen is a short blade: from 11-27 it fought with short
            # blades at 0% (-5 to hit) while long blades sat at 95%
            order.insert(0, wsk)
        order += sorted(k for k in skills if k not in NO_PRACTICE)
        for sk in dict.fromkeys(order):
            if self.pracs <= 0:
                break
            if sk not in skills or skills[sk] >= 50:
                continue
            # one session adds only a few %: practice until the trainer's cap
            for _ in range(10):
                r = self.cmd(f"practice {sk}")
                log.info("practice %s: %s", sk, r.strip().split("\n")[0][:80])
                m = re.search(r"You have (\d+) practice", r)
                low = r.lower()
                if "earn some more practice" in low or "no practice" in low:
                    self.pracs = 0
                    break
                if "you practice" not in low:
                    break       # taught everything, not ready, can't teach it here
                self.pracs = int(m.group(1)) if m else self.pracs - 1
                if self.pracs <= 0 or "on your own now" in low:
                    break
        t = self.cmd("practice", timeout=5, expect=r"practice sessions")
        self.state["skills"] = {m.group(1).strip(): int(m.group(2))
                                for m in re.finditer(r"([a-z][a-z ]+?)\s+(\d+)%", t)}

    def weapon_skill(self):
        """The practice skill for the wielded weapon, from its identify ("Weapon
        type: short blade" -> "short blades"), if the skill list has it."""
        info = self.id_info(self.weapon) if getattr(self, "weapon", None) else None
        m = re.search(r"Weapon type:\s*([a-z][a-z ]*[a-z])", (info or {}).get("raw", ""), re.I)
        if not m:
            return None
        wt = m.group(1).lower()
        skills = self.state.get("skills", {})
        for cand in (wt, wt + "s", wt + " arms"):
            if cand in skills:
                return cand
        return None

    def refresh_skills(self, max_age=1800):
        """Re-read the skill list now and then: kick, pummel and the rest grow by
        use, and combat_skill() picks by what they are now."""
        if time.time() - getattr(self, "skills_at", 0) < max_age:
            return
        self.skills_at = time.time()
        t = self.cmd("practice", timeout=5, expect=r"practice sessions")
        skills = {m.group(1).strip(): int(m.group(2))
                  for m in re.finditer(r"([a-z][a-z ]+?)\s+(\d+)%", t)}
        if skills:
            self.state["skills"] = skills

    def combat_skill(self):
        """The attack skill for a combat round. Disarm once a fight (no lag when
        the foe has no weapon). Then, while the fight is going well (hp 70%+),
        half the rounds train the least-learned of TRAIN_ATTACKS: they sat at the
        trainer's 17% because only use raises them, and each one maxed pays
        1000 x its level in bonus xp (learn_from_success). Otherwise the best
        hitter: kick (1..level) or pummel (a flat min(level, 40) from L30) by
        expected damage; while pummel is still the weaker one it gets a third of
        the rounds, so use can raise it."""
        sk = self.state.get("skills", {})
        if sk.get("disarm", 0) > 0 and not getattr(self, "disarm_tried", False) \
                and getattr(self, "wielding", True):
            self.disarm_tried = True
            return "disarm"
        if self.hp >= 0.7 * self.maxhp and random.random() < 0.5:
            train = [a for a in TRAIN_ATTACKS if sk.get(a, 0) > 0]
            if train:
                low = min(sk[a] for a in train)
                return random.choice([a for a in train if sk[a] <= low + 2])
        kick, pum = sk.get("kick", 0), sk.get("pummel", 0)
        if pum > 0 and self.level >= 30:
            if pum * min(self.level, 40) >= kick * self.level / 2 or not kick \
                    or random.random() < 0.33:
                return "pummel"
        return "kick" if kick > 0 else None

    def warm_up(self):
        """Warmup when it is due (see warcry)."""
        if self.fighting or not self.knows("warmup") \
                or time.time() < getattr(self, "warmup_next", 0):
            return
        # still on from before a restart (the max it gave is on record): the
        # wear-off line brings us back
        w = self.state.get("warm_max") or {}
        if w.get("level") == self.level and self.maxhp >= w.get("hp", 10 ** 9):
            self.warmup_next = time.time() + 600
            return
        # (wait for its own answer, like frenzy in warcry)
        r = self.cmd("warmup", timeout=8, expect=r"warm-up|cramps|already|can't|cannot").lower()
        ok = "rigorous warm-up" in r
        # "cramps" is skills.dat's Missvict, what spell_smaug says when the
        # affect is already on: every one today (19) fell inside the 40 minutes
        # after a success, and each try holds commands 5 s. Wait for the
        # wear-off line (an hour at most, in case it was missed)
        # ...unless its wear-off line was the last we heard of it: then the
        # cramp is the skill failing (95%), and an hour's wait left three ninja
        # leader fights at 1303 max hp for 1387 (09:15-10:15 on 12-26)
        off = getattr(self, "warm_off", False)
        if ok:
            self.warm_off = False
        self.warmup_next = time.time() + (4 * 3600 if ok else 600 if "cramps" not in r
                                          else 60 if off else 3600)
        log.info("warmup: %s", "done" if ok else "failed (cramps); again in a minute" if off
                 and "cramps" in r else "already on (cramps)" if "cramps" in r
                 else r.strip().split("\n")[0][:60])
        # the game holds the next command a few seconds: walking straight on
        # read each step's reply one late (16:30 on 12-25, "replies lagging")
        self.read(timeout=3)
        if ok:
            self.cmd("")
            self.state["warm_max"] = {"level": self.level, "hp": self.maxhp}

    def warcry(self):
        """Buffs before a fight. Warmup (+level hp, +1 dex for level*10 ticks)
        when its wear-off ("Your muscles have cooled down") was seen or never
        cast; frenzy about every 20 minutes (it lasts level ticks). A failure
        (both grow by use) tries again in 1-2 minutes."""
        self.warm_up()
        if not self.knows("frenzy") or time.time() < getattr(self, "frenzy_next", 0):
            return
        # wait for its own answer: after a warmup the game holds the next
        # command a few seconds, cmd() came back empty ("frenzy: " in the log),
        # and the `kill` that followed read frenzy's reply as its own. At 10:06
        # on 12-25 that left fight() thinking no fight had begun with the ninja
        # leader, and the walk code picked the fight up
        r = self.cmd("frenzy", timeout=8, expect=r"adrenaline|[Yy]ou fail|can't|cannot|already|too tired")
        ok = "adrenaline is charged" in r.lower()
        self.frenzy_next = time.time() + (1200 if ok else 120)
        log.info("frenzy: %s", "charged" if ok else r.strip().split("\n")[0][:60])

    def hitroll(self):
        t = self.cmd("worth", expect=r"Hitroll")
        a = re.search(r"Alignment:\s*(-?\d+)", t)
        if a:
            self.state["alignment"] = int(a.group(1))
        m = re.search(r"Hitroll:\s*(-?\d+)", t)
        if m:
            self.state["hitroll"] = int(m.group(1))
        return int(m.group(1)) if m else None

    def learn_alignment(self, line):
        """After a kill: how did it move our alignment? Kept per mob (its last
        move) so that while our race is troubled by it we stop killing the
        mobs that push it further. At 1000, the cap, a kill that leaves it
        unchanged counts as one that raises it."""
        before = self.state.get("alignment")
        self.hitroll()
        after = self.state.get("alignment")
        if before is None or after is None:
            return
        if after == before and before < 1000:
            # no change below the cap: the foe fled rather than died (Knat's
            # townsfolk do), so there is nothing to learn
            return
        st = self.state["mob_stats"].setdefault(line, {})
        st["align"] = after - before if (after - before or after < 1000) else 1
        st["align_at"] = before
        hist = st.setdefault("align_hist", [])
        hist.append([before, st["align"]])
        del hist[:-12]
        towns = [t.lower() for t in self.cfg.get("align_towns", ["Town of Knat"])]
        area = (self.map.rooms.get(self.room) or {}).get("area") or ""
        # not in an align town: Knat's citizens wander, and waiting 20 minutes in
        # the room of the last kill (#80014, #80035 on 11-13) beat sweeping its streets
        if after < before and self.room and not any(t in area.lower() for t in towns):
            # where good prey lives: the hunt goes back (and waits for respawns).
            # One kill that raised it no longer drops the room: the citizens'
            # +1 at 776 did, though they lower it at most alignments below 820
            self.state.setdefault("good_rooms", {})[self.room] = time.time()
        if after != before:
            log.info("alignment %d -> %d killing %s", before, after, line[:50])

    def worn_count(self):
        t = self.cmd("equipment", expect=r"You are using")
        if "You are using" not in t:
            # a lagging reply isn't an empty hand: it had the bot hunting the
            # goblin chieftan for the war axe it was wielding
            return self.worn or 0
        self.wielding = "<wielded>" in t
        self.empty_slots = {w for w, (label, n) in SLOTS.items()
                            if len(re.findall(r"^<(?:worn |used |)" + label + ">", t, re.M)) < n}
        # skip every parenthetical before the name: the condition and item flags.
        # ".*?\)" stopped after "(in superb condition)" and kept "(Magical) a war
        # spear", which isn't the identified "a war spear": the weapon scored 0, so
        # weapon_weak() added 2 to every kill level and the gear grind hunted the
        # ash staff (worse) 30 times and a second war spear (11-17)
        m = re.search(r"^<wielded>\s+(?:\([^)]*\)\s*)*(.+?)\s*$", t, re.M)
        # blind, `equipment` lists "something." for each item: at 19:58 on 12-12
        # that became self.weapon, a disarm at 20:02 sent "get something", and
        # the elven longsword stayed on the floor of #9635 (bare-handed to 139 hp,
        # then two near-dead flees). Keep the name we knew
        if m and m.group(1).rstrip(".").lower() == "something":
            pass
        else:
            self.weapon = m.group(1) if m else None
            if self.weapon:
                self.state["last_weapon"] = self.weapon
        # what each slot holds, for id_verdict's slot comparison
        self.worn_by_slot = {}
        for slot, (label, _) in SLOTS.items():
            self.worn_by_slot[slot] = re.findall(
                r"^<(?:worn |used |)" + label + r">\s+(?:\([^)]*\)\s*)*(.+?)\s*$", t, re.M)
        # (slot label, condition, name) of everything worn, for repair_trip
        self.worn_cond = re.findall(
            r"^<([a-z ]+)>\s+\(([^)]*)\)\s*(?:\([^)]*\)\s*)*(.+?)\s*$", t, re.M)
        self.worn = len(re.findall(r"^<[a-z ]+>", t, re.M))
        return self.worn

    def repair_trip(self):
        """Worn gear that reads "in need of repair" or worse goes to the
        blacksmith (config repair_room): take it off, `repair`, put it back on.
        True if it walked."""
        room = str(self.cfg.get("repair_room") or "")
        if not room or room not in self.map.rooms or self.fighting or not self.room \
                or time.time() - self.state.get("repair_tried", 0) < REPAIR_GAP:
            return False
        bad = [w for w in getattr(self, "worn_cond", [])
               if REPAIR_COND.search(w[1]) and not re.search(r"light|held", w[0])]
        if not bad or self.hp < 0.8 * self.maxhp:
            return False
        path = [] if self.room == room else self.map.path_to(
            self.room, lambda rid: rid == room, self.level)
        if path is None or len(path) > REPAIR_STEPS:
            return False
        self.state["repair_tried"] = time.time()
        log.info("repairs: %s; %d steps to #%s", ", ".join("%s (%s)" % (n, c) for _, c, n in bad),
                 len(path), room)
        self.set_goal("is off to the blacksmith")
        short = REPAIR_CP - self.state.get("copper", 0)
        if short > 0 and self.state.get("bank_cp", 0) > 0:
            self.withdraw(short)
        if (self.room != room and not self.goto(lambda rid: rid == room, why="repairs")) \
                or self.room != room or self.fighting:
            return True
        flat = lambda t: " / ".join(l.strip() for l in PROMPT_RE.sub("", t).splitlines()
                                    if l.strip())[:160]
        mended = 0
        seen = set()
        for label, cond, name in bad:
            if name in seen:
                continue
            seen.add(name)
            kw = self.state.get("item_kw", {}).get(name, self.item_kw(name))
            # two of a name (a gorget on each neck slot, a bracer on each
            # wrist): `remove` takes the first, and at 22:03 and 22:16 on 12-25
            # that was the sound one ("looks fine to me!") while the other went
            # on to "great need", which holds an attack round back. Take every
            # one off, `repair` each by number, wear them all again
            copies = sum(1 for _, _, n2 in self.worn_cond if n2 == name)
            # each command's own answer: at 11:22 on 12-25 "a stray cat leaves
            # north." was read as the reply to `remove shield`, the shield
            # counted as stuck, and it went back on unmended for two hours
            offs, off = 0, ""
            for _ in range(copies):
                off = self.cmd(f"remove {kw}", timeout=6,
                               expect=r"stop using|aren't (?:wearing|using)|not (?:wearing|using)|don't have|can't")
                if "stop using" not in off.lower():
                    break
                offs += 1
            if not offs:
                log.info("repairs: could not take off %s ('%s'): %s", name, kw, flat(off))
                continue
            said, w = [], ""
            try:
                for i in range(offs):
                    t = self.cmd("repair %s%s" % ("%d." % (i + 1) if i else "", kw), timeout=6,
                                 expect=r"charges you|looks fine|afford|anything with|don't have|"
                                        r"can't do that|not welcome|too busy|come back")
                    mended += "charges you" in t
                    said.append(flat(t))
            finally:
                for _ in range(offs):
                    w = self.cmd(("wield " if label == "wielded" else "wear ") + kw, timeout=6,
                                 expect=r"You (?:wear|use|wield|hold|put|place|strap|fit)|can't|already")
            log.info("repair %s (%s%s): %s | %s", name, cond, ", %d of them" % offs if offs > 1 else "",
                     " || ".join(said), flat(w))
        self.worn_count()
        if "shield" in getattr(self, "empty_slots", set()) or not self.wielding:
            log.warning("repairs: something did not go back on; wearing all")
            self.cmd("wear all", timeout=6, expect=r"You (?:wear|use|wield|hold|put)|nothing")
            self.worn_count()
        still = [n for l, c, n in self.worn_cond if REPAIR_COND.search(c)]
        log.info("repairs done: %d mended%s", mended,
                 "; still worn out: " + ", ".join(still) if still else "")
        if still:
            self.state["repair_tried"] = time.time() - REPAIR_GAP + 600     # again in 10 min
        self.coins()
        return True

    def regear(self):
        """Refit from the newbie armour chest (and Gurg's weapons) when naked."""
        self.last_regear = time.time()
        rooms = [rid for rid, r in self.map.rooms.items()
                 if any("chest full of armor" in t for t in r["things"])]
        if rooms:
            self.state["chest_room"] = rooms[0]
        elif self.state.get("chest_room") in self.map.rooms:
            # remembered: hallucinated looks (and maybe a repop) dropped the chest
            # from #1731's contents, and regear gave up for two days
            rooms = [self.state["chest_room"]]
        if rooms and self.goto(lambda rid: rid in rooms, why="regear"):
            self.fill_from_chest()
        else:
            log.info("regear: no armour chest known (#1731's was gone on 11-07)")
        self.worn_count()
        if not self.wielding:
            # Gurg's weapons don't depend on the chest: on 11-07 the chest had
            # vanished, and regear returning early left it fighting bare-handed
            smithy = self.find_room(lambda r: any("Cyclopean blacksmith" in t for t in r["things"]))
            if self.goto(smithy, why="weapon"):
                t = self.cmd("say I need a weapon", timeout=5, expect=r"gives you")
                m = re.search(r"gives you (.+?)\.", t)
                log.info("Gurg: %s", m.group(0) if m else PROMPT_RE.sub("", t).strip()[:80])
                if m:
                    self.use_item("wield", m.group(1))
        log.info("regeared: wearing %d items", self.worn_count())

    def retry_fumble(self, command, tries=4):
        """Send command again while the game fumbles it ("You go to reach for it,
        but pick your nose instead.", "...but it's under a pile of other
        stuff...", "It's just beyond your grasp...") or is still busy ("In just a
        second..."). Seen from 11-07 at favor shunned; none of them is a no."""
        for _ in range(tries):
            t = self.cmd(command)
            if "In your dreams" in t:
                # put to sleep mid-errand ("You collapse into a deep sleep." with
                # no sleep sent, at favor shunned): up again and retry
                self.cmd("wake")
                self.cmd("stand")
                continue
            if not FUMBLE_RE.search(t):
                break
            time.sleep(1)
        return t

    def fill_from_chest(self):
        """Wear what fits empty slots from the newbie chest here."""
        self.stow()     # 5 items fit: scrolls into the bag first
        t = self.cmd("look in chest", expect=r"contains")
        for name in re.findall(r"^\s+(.+?)\s*(?:\(\d+\))?$", t.split("contains:", 1)[-1], re.M):
            if PROMPT_RE.search(name) or name == "Nothing.":
                continue
            kw = self.item_kw(name)
            g = self.retry_fumble(f"get {kw} chest")
            if "You get" in g:
                w = self.retry_fumble(f"wear {kw}")
                off = re.search(r"You stop using (.+?)\.", w)
                if off and BURNABLE_LIGHT.search(off.group(1)) and not BURNABLE_LIGHT.search(name):
                    # the chest's eye of Hilorex for a torch: keep the eye
                    okw = self.item_kw(off.group(1))
                    log.info("chest: %s replaces %s", name, off.group(1))
                    self.cmd(f"drop {okw}")
                    self.cmd(f"sacrifice {okw}")
                    continue
                if off or not re.search(r"You (wear|wield|hold|don|fit|place|slip)", w):
                    # only fill empty slots: after the 11:44 death the chest's
                    # medallion displaced the black crow's feathers, which went
                    # into the chest, and a full pack left the Visor of Hilorex
                    if off:
                        self.cmd(f"wear {self.item_kw(off.group(1))}")
                    self.cmd(f"put {kw} chest")
        self.inventory()
        for it in list(self.inv):
            if not KEEP_ITEM.search(it):  # already wearing one of those
                self.cmd(f"put {self.item_kw(it)} chest")

    def rebuild_gear(self, why):
        """The corpse and the gear on it are gone for good: start rebuilding the
        kit straight away instead of waiting on the regear timer. Things bought
        from config gear_buy that aren't worn or carried any more come off
        gear_bought, so gear_trip buys them again once our level allows."""
        log.info("REBUILD gear (%s): wearing %d of %d", why, self.worn_count(), GEARED)
        self.inventory()
        have = " ".join([self.cmd("equipment", expect=r"You are using")]
                        + getattr(self, "inv", []) + getattr(self, "bag", [])).lower()
        bought = self.state.setdefault("gear_bought", [])
        lost = [n for n in bought if n.split(" ", 1)[-1].lower() not in have]
        for n in lost:
            bought.remove(n)
        if lost:
            log.info("REBUILD: buying again when we can: %s", ", ".join(lost))
        self.state["rebuild_since"] = time.time()
        self.last_regear = self.last_gear_trip = 0
        self.__dict__.pop("armour_visits", None)    # look everywhere for armour again
        self.regear()

    def retrieve_corpse(self):
        target = self.state.get("corpse_room")
        self.state["corpse_room"] = None
        if not target or target not in self.map.rooms:
            return
        if self.map.rooms[target].get("avoid_until", 0) >= self.level:
            log.info("corpse in #%s is in a closed area; leaving it", target)
            self.rebuild_gear("corpse in a closed area")
            return
        # armed first: after a death in Perawindale it walked back unarmed and
        # died again 15 minutes later
        # (not when it's a few steps off: the chest's gear filled the slots and
        # the inventory before the corpse's own could go back on)
        near = self.map.path_to(self.room, lambda rid: rid == target, self.level + 5)
        if (near is None or len(near) > 5) and (self.worn_count() < GEARED or not self.wielding):
            self.regear()
        log.info("going back for corpse in #%s", target)
        if self.goto(lambda rid: rid == target, allow=target, why="corpse") \
                and self.loot_corpse():
            return
        # no way there, or it had decayed (after the Yigos death on 11-08 the
        # walk failed silently and it went on in six pieces of orc loot)
        self.rebuild_gear(f"corpse in #{target} not recovered")

    def close_deadly_area(self, rid):
        """A second death in one area within 6 hours closes the area's known
        vnum range for 3 levels (state.json -> auto_avoid), as config
        avoid_ranges would. Draywin killed us 3 times, the Magus Tower and
        Perawindale twice each, before being closed by hand."""
        # a death inside a closure that has run out: it reopened too soon, so the
        # whole range shuts again for 12 levels. At L29 on 11-21 the Magus Tower
        # checkpoint (shut through L27 after a death at L19) and Scotia's
        # grayknight (deaths at L9, L13, L21) each killed it from full hp in
        # seconds, an hour apart: two supplications, favor loved -> praised
        if rid.isdigit():
            for a in self.cfg.get("avoid_ranges", []) + self.state.get("auto_avoid", []):
                if a["from"] <= int(rid) <= a["to"] and a["until_level"] <= self.level:
                    until = self.level + 2 * MAULED_SLACK
                    self.state.setdefault("auto_avoid", []).append(
                        {"from": a["from"], "to": a["to"], "until_level": until,
                         "why": f"died at L{self.level} after it reopened: {a.get('why', '')[:80]}"})
                    for r in self.map.rooms:
                        self.apply_avoid(r)
                    log.warning("REOPENED TOO SOON: #%d-%d shut again until L%d",
                                a["from"], a["to"], until)
                    break
        area = self.map.rooms[rid].get("area")
        if not area:
            return
        deaths = self.state.setdefault("area_deaths", {}).setdefault(area, [])
        deaths[:] = [t for t in deaths if time.time() - t < 6 * 3600] + [time.time()]
        if len(deaths) < 2:
            return
        ids = [r for r, v in self.map.rooms.items() if v.get("area") == area]
        # never shut ourselves out of home: food, training, money
        if any(self.is_trainer(r) or self.is_bank(r) or any(
                "Hilorex" in t for t in self.map.rooms[r]["things"]) for r in ids):
            return
        lo, hi = min(int(r) for r in ids), max(int(r) for r in ids)
        if hi - lo > 400:
            return      # scattered vnums: a range would shut other areas too
        until = self.level + 3
        self.state.setdefault("auto_avoid", []).append(
            {"from": lo, "to": hi, "until_level": until, "area": area,
             "why": f"{len(deaths)} deaths in 6 hours at L{self.level}"})
        for r in ids:
            self.apply_avoid(r)
        log.warning("CLOSED %s (#%d-%d) until L%d: %d deaths there in 6 hours",
                    area, lo, hi, until, len(deaths))

    def timed_shut(self, rid, secs, depth=1):
        """Shut a room and its neighbours above our level for `secs`, then put
        their old ratings back (the reopen list, as for good-prey rooms)."""
        area = self.map.rooms[rid].get("area")
        before = {k: r["danger_level"] for k, r in self.map.rooms.items() if r.get("area") == area}
        self.quarantine_near(rid, self.level + FLEE_SLACK, depth=depth)
        changed = {k: lvl for k, lvl in before.items() if self.map.rooms[k]["danger_level"] != lvl}
        if changed:
            self.state.setdefault("reopen", []).append({"at": time.time() + secs, "rooms": changed})
        log.info("fled in #%s (%s): %d rooms shut for %d min", rid, area, len(changed), secs // 60)

    def quarantine_near(self, rid, level, depth=3):
        """Quarantine a room and its same-area neighbours within `depth` steps up
        to `level`. Aggressive mobs roam: Bachla'naer rats chased it through
        #4559, #4563, #4552 and #4558 (four flees, then a death on 11-08) while
        only the room it fled from was shut each time."""
        area = self.map.rooms[rid].get("area")
        # ...but a sentinel never leaves its lair: the behir (#1041, 12-08 19:23)
        # and the bowlers' flees shut junction #1038/#1046 with it, cutting off
        # the trapper and cave fisher twice in one evening. When the room's lair
        # mob was there, shut only the room
        lair = [l for l in getattr(self, "lairs", {}).get(rid, [])
                if any(t.startswith(l[:40]) for t in self.map.rooms[rid].get("things", []))]
        if lair and depth > 0:
            log.info("#%s is the lair of a sentinel (%s): shutting only that room",
                     rid, lair[0][:50])
            depth = 0
        seen, edge = {rid}, [rid]
        fresh = self.__dict__.setdefault("fresh_quarantine", {})
        # config corridor_rooms (the tunnels' way to the Sands, #1002-#1099) are
        # never shut: at 09:01 on 12-11 a giant cave rat's ambush at junction
        # #1046 shut 17 rooms to L47 and cut off the Sands (~1M xp an hour) for
        # a level. Hurt walks there are avoided instead (scroll home)
        corridor = set(self.cfg.get("corridor_rooms", []))
        for _ in range(depth + 1):
            nxt = []
            for cur in edge:
                r = self.map.rooms[cur]
                if cur not in corridor:
                    r["danger_level"] = max(r["danger_level"], level)
                    fresh[cur] = time.time()
                for tgt in r["exits"].values():
                    if tgt in self.map.rooms and tgt not in seen \
                            and self.map.rooms[tgt].get("area") == area:
                        seen.add(tgt)
                        nxt.append(tgt)
            edge = nxt
        log.info("quarantined %d rooms around #%s to L%d", len(seen) - len(edge), rid, level)

    def mauled(self, within=20):
        """The fight that just ended took 40%+ of max hp within `within` seconds
        of starting: a killer far beyond us, not a bad run of rounds. At L26 a
        gnoll fighter in Draywin did 249 of 384 hp in its first round (11-20)."""
        t0, hp0 = getattr(self, "combat_began", (0, 0))
        return time.time() - t0 <= within and (hp0 or 0) - (self.hp or 0) >= 0.4 * self.maxhp

    def on_death(self):
        self.state["deaths"] += 1
        self.state["last_death"] = self.state["last_setback"] = time.time()
        died_in = getattr(self, "death_vnum", None) or self.room
        self.death_vnum = None
        if died_in not in self.map.rooms:
            died_in = None
        log.warning("DIED in #%s", died_in)
        # the mob we chose to fight gets the blame even when we died somewhere
        # we couldn't place (a giant snake chased us through two flees)
        blamed = set()
        line, when = getattr(self, "last_fight", (None, 0))
        if line in self.state["mob_lines"] and time.time() - when < 300:
            blamed.add(line)
        # DoD's lightning strike (update.c): 80% of max hp per roll, and "Lightning
        # flashes in the sky." is str1[0] and str1[1], so one echo rolls twice.
        # Both hit at #4604 on 12-08 21:12 (745/808 hp): the room and area are
        # not to blame. The 13 rooms shut around it cut off the tunnels, and the
        # stay that followed earned nothing for 90 minutes
        struck = time.time() - getattr(self, "lightning_at", 0) < 20
        if struck and died_in:
            log.warning("killed by lightning in #%s: no room or area blame", died_in)
            self.state["corpse_room"] = died_in
        if died_in and not struck:
            r = self.map.rooms[died_in]
            # each death there adds two more levels: #249's shadow guardian has
            # killed it at L20 and again at L23 once the first quarantine ran out
            r["deaths"] = r.get("deaths", 0) + 1
            r["danger_level"] = max(r["danger_level"], self.level + 2 * r["deaths"])
            if self.mauled(30):
                # killed within seconds: level + 2 reopened Draywin's gnoll at L26
                # after it killed us at L19, and it killed us again in two rounds
                until = self.level + MAULED_SLACK
                log.warning("mauled to death in seconds: shutting #%s's surroundings until L%d",
                            died_in, until)
                r["danger_level"] = max(r["danger_level"], until)
                self.quarantine_near(died_in, until, depth=5)
            else:
                self.quarantine_near(died_in, self.level + 2)
            blamed.update(l for l in r["things"] if l in self.state["mob_lines"])
            self.state["corpse_room"] = died_in
        for line in blamed:
            st = self.state["mob_stats"].setdefault(line, {})
            st["deaths"] = st.get("deaths", 0) + 1
            st["level"] = self.level
        self.fighting = False
        self.last_regear = 0  # check gear right after the corpse run
        if died_in and not struck:
            self.close_deadly_area(died_in)
        time.sleep(3)
        self.conn.take()
        self.cmd("")
        self.cmd("stand")
        self.room = None
        self.localize()
        if self.supplicate_corpse():
            log.info("corpse returned by %s", self.state["deity"])
        self.save()

    # ---------------------------------------------------------------- brain
    def step(self):
        self.map.level_now = self.level
        self.hold_one_round_killers()
        self.update_fence()
        if self.state.pop("regear_once", False):
            self.regear()   # owner-queued: fill empty slots from the chest
        for kw in self.state.pop("remove_once", []):
            # owner-queued: take off a worn item that turned out bad, then drop it
            log.info("removing %s (queued)", kw)
            self.cmd(f"remove {kw}")
            self.cmd(f"drop {kw}")
            self.cmd(f"sacrifice {kw}")
        self.handle_tells()
        # config recall_point (player.c do_setrecall, the mortal `recall` command):
        # 2 = Blackmoor Square. A Sands visit cost a 23 cp scroll home and a 50 cp
        # fare back, while a troll dropped ~49 cp: the bank fell 9,214 -> 3,997 cp
        # from 12-12 to 12-14. Landing at Blackmoor, the walk back is free
        want = self.cfg.get("recall_point")
        if want and self.state.get("recall_point_set") != want and not self.fighting:
            t = PROMPT_RE.sub("", self.cmd(f"recall {want}") or "").strip()
            log.info("recall point %s: %s", want, t[:80])
            if "Recall set" in t:
                self.state["recall_point_set"] = want
                self.state.pop("recall_room", None)     # learned again on the next recite
        # go_home.flag (owner): walk home (Blackmoor -> #16835 west -> the hideout
        # is free) and wait there, so a restart doesn't cost a voyage
        flag = os.path.join(HERE, "go_home.flag")
        try:
            # a flag nobody acted on: at 09:21 on 12-16 a stray watcher set one
            # with no restart waiting, and the bot held at home until 10:38
            if os.path.exists(flag) and time.time() - os.path.getmtime(flag) > 1800:
                os.remove(flag)
                log.warning("go_home.flag over 30 minutes old: removed, back to work")
        except OSError:
            pass
        if os.path.exists(flag) and not self.fighting:
            area = (self.map.rooms.get(self.room) or {}).get("area")
            if self.room and self.on_mainland() and area not in self.cfg.get("first_areas", []):
                fence, self.map.fence = self.map.fence, None
                try:
                    path = self.map.path_to(self.room, lambda rid: rid == HOME_ROOM, self.level)
                finally:
                    self.map.fence = fence
                if path:
                    log.info("go_home.flag: walking %d steps home", len(path))
                    self.set_goal("is heading home")
                    self.map.fence = None
                    self.walk(path, stop_for_mobs=False, urgent=True)
                    return
            if self.room and not self.on_mainland():
                self.set_goal("is waiting at home")
                self.rest(idle=True)
                return
        if time.time() < getattr(self, "blind_until", 0) and not self.fighting:
            self.cmd("rest")
            self.read(timeout=50)
            self.room = None
            self.localize()
            return
        if getattr(self, "goal", None):
            self.set_goal(self.goal)
        if time.time() - self.last_who > 600:
            self.refresh_who()
        if time.time() - self.last_save > 60:
            self.save()
            self.cmd("save")
        if time.time() - self.last_score > 300:
            self.refresh_score()
            self.coins()    # favor and money
        if self.room is None:
            self.localize()
            return
        if self.fighting:
            self.fight_loop(None)
            return
        if getattr(self, "light_out", False):
            self.light_out = False
            self.worn_count()
            if "light" in getattr(self, "empty_slots", set()):
                log.info("our light went out: lighting a spare")
                if self.light_trip():
                    return
        if time.time() - (getattr(self, "link_blocked_at", None) or time.time()) > 3600:
            self.link_blocked_at = None
            for rid, cmds in self.map.links.items():
                for c in cmds:
                    if (self.map.rooms.get(rid) or {}).get("blocked", {}).pop(c, None):
                        log.info("bribe link %r in #%s open again", c, rid)
        for entry in list(self.state.get("reopen", [])):
            if time.time() >= entry["at"]:
                for rid, lvl in entry["rooms"].items():
                    if rid in self.map.rooms:
                        self.map.rooms[rid]["danger_level"] = lvl
                self.state["reopen"].remove(entry)
                log.info("reopened %d rooms shut for a while after a flee", len(entry["rooms"]))
        if self.map.rooms.get(self.room, {}).get("name") == "Limbo":
            # after the server came back on 11-11 it logged in to Limbo (#2):
            # "'Myrlith' will take a person back to the Isle of Myrlith." It slept
            # there, thirsty, with recall refused for want of favor
            self.cmd("wake")
            self.cmd("stand")
            t = self.cmd("myrlith")
            log.info("left Limbo: %s", PROMPT_RE.sub("", t).strip().split("\n")[0][:80])
            self.room = None
            self.localize()
            return
        # nearly dead and something is still after us (it followed us out of a
        # flee): resting here is how the last death happened, so pray our way out
        if self.hp < 0.25 * self.maxhp \
                and time.time() - getattr(self, "last_attacked", 0) <= 120 \
                and getattr(self, "recalled_at", 0) < getattr(self, "last_attacked", 0) \
                and (self.recite_return("hunted while nearly dead")
                     or self.supplicate_recall("hunted while nearly dead")):
            # a scroll first (23 cp): at 23:59 on 11-27 the prayer cost ~420 favor
            # (loved -> cherished) with a scroll of return in the pack
            return
        if self.room is None:
            return      # the recall moved us somewhere `look` couldn't place (hp below 0)
        # nearly dead: thirst can wait; walking (or climbing out of a pit) can kill
        # ...unless something here attacks us: then retreating (rest()) is safer
        if self.hp < 0.25 * self.maxhp and not self.near_danger() \
                and time.time() - getattr(self, "last_attacked", 0) > 120:
            hr = getattr(self, "hurt_room", (None, 0))
            if hr[0] == self.room and time.time() - hr[1] < 900:
                # the room hurt us with nothing to fight: never sleep in it
                self.quarantine_near(self.room, 99, depth=0)
                self.map.save()
                out = [d for d, t in self.map.rooms[self.room]["exits"].items()
                       if t and t != "X" and t in self.map.rooms and t != self.room]
                log.warning("hp %d/%d: hurt by room #%s itself; leaving %s before resting",
                            self.hp, self.maxhp, self.room, out[:1] or "by scroll")
                self.cmd("wake"); self.cmd("stand")
                if out:
                    self.move(out[0])
                elif not self.recite_return("hurt by the room"):
                    self.supplicate_recall("hurt by the room")
                self.hurt_room = (None, 0)
                return
            log.info("hp %d/%d: resting where we are before anything else", self.hp, self.maxhp)
            self.set_goal("is resting to heal")
            self.sleep_until_healed()
            return
        if self.thirsty and (self.water_source(self.room) or self.water_known()):
            self.set_goal("is off to find a drink")
            self.handle_thirst()
            return
        if self.hungry:
            self.set_goal("is off to find food")
            self.handle_hunger()
        if self.desperate() and (self.recite_return("no food or water known")
                                 or self.supplicate_recall("no food or water known")):
            return
        # starving with no known food: resting barely heals, so search instead
        foraging = (self.hungry and not self.food_known()) or (
            self.thirsty and not self.water_known())
        # hunger and thirst only drain a little hp; exploring hurt is what kills
        if foraging and self.hp >= 0.5 * self.maxhp and self.mv >= 0.2 * self.maxmv:
            if self.forage():
                return
        if self.hp < 0.6 * self.maxhp or self.mv < 0.2 * self.maxmv:
            # a potion round's potions before the sleep: round_heal stood only
            # before the 70% rest below, so the three fights of 12-25 that
            # ended under 60% (707, 740, 542 hp) were slept off for 10-18
            # minutes first, 20 hp a minute, with the potions in hand
            if self.hp < 0.6 * self.maxhp and self.round_heal():
                return
            self.rest()
            return
        if self.tend_mind():
            return
        if self.cfg.get("hold"):
            # config hold: stay logged in, fed and safe, and do nothing else.
            # Set at L23 after the corpse with the war spear and armour was
            # lost: in the newbie chest's gear every hunt cost 45k-xp flees
            # (1.5M xp and two deaths in five hours) and no shop would sell it gear
            if not self.is_haven(self.room or ""):
                path = self.map.path_to(self.room, self.is_haven, self.level)
                if path:
                    self.set_goal("is holding in a safe room")
                    self.walk(path, stop_for_mobs=False)
                    return
            self.set_goal("is holding in a safe room")
            self.rest(idle=True)
            return
        # not from inside a first_areas area (the Sands): at 22:08 on 12-13 the
        # L49 level-up walked it 64 steps out through the desert and the tunnels
        # to Blackmoor's skills master, arriving at 423/869. The scroll home
        # after the next fight lands near Oleidon anyway
        in_first = (self.map.rooms.get(self.room) or {}).get("area") in self.cfg.get("first_areas", [])
        if self.leveled and not in_first \
                and self.map.path_to(self.room, self.is_trainer, self.level) is not None:
            self.set_goal("is training at the skills master")
            self.handle_practice()
            return
        if self.state.get("corpse_room"):
            self.set_goal("is recovering its corpse")
            self.retrieve_corpse()
            return
        if time.time() - getattr(self, "last_regear", 0) > 900:
            self.last_regear = time.time()
            if self.worn_count() < GEARED or not self.wielding:
                self.regear()
                return
            light = (getattr(self, "worn_by_slot", {}).get("light") or [""])[0]
            if BURNABLE_LIGHT.search(light) and not self.on_mainland() \
                    and time.time() - self.state.get("light_regear", 0) > 6 * 3600:
                # the chest restocks the eye of Hilorex: trade the torch back
                self.state["light_regear"] = time.time()
                log.info("holding %s: fetching a lasting light from the chest", light)
                self.regear()
                return
        self.stock_up()
        # a scroll of return in hand, not in the bag: see stow()
        if any(re.search(WANTS[1][1], i, re.I) for i in getattr(self, "bag", [])) \
                and not any(re.search(WANTS[1][1], i, re.I) for i in getattr(self, "inv", [])) \
                and not self.fighting:
            # the pack holds 9 now: "len(inv) < 5" kept the scroll bagged with 6
            # kinds carried, so the 17:44 (12-11) Sands flee had none to read and
            # the lamia caught it twice more (279 -> 157 hp, 3 x 186k)
            n, cap = getattr(self, "inv_cap", (len(getattr(self, "inv", [])), 5))
            if n < cap:
                self.fetch(WANTS[1][1])
        self.check_shop()
        self.note_floor_items()
        # waiting at a good-prey room (overseas, a fare away): no errands. A
        # shopping trip for return scrolls walked it off #10552 at 17:48 on 11-12
        good = self.state.get("good_rooms", {})
        waiting = self.align_hunting() and self.room in good and time.time() - max(
            good[self.room], getattr(self, "good_visits", {}).get(self.room, 0)) < 1200
        # ...nor on the way to a config round: at 14:49 on 12-19 the walk stopped
        # at the Elaevyan landing, a shopping trip (one flying scroll in hand)
        # took the boat back to Blackmoor, and the round set out again 90 s later
        waiting = waiting or self.round_under_way()
        if not waiting and self.shopping_trip():
            return
        if not waiting and self.repair_trip():
            return
        if not waiting and self.id_trip():
            return
        if not waiting and self.gear_trip():
            return
        if not waiting and self.target_trip():
            return
        if time.time() - getattr(self, "last_id_gear", 0) > 300 and not self.fighting:
            self.last_id_gear = time.time()
            if self.identify_gear():
                return
        if not waiting and self.bank_trip():
            return
        tgt = self.pick_target()
        if tgt:
            if "fighting YOU" in tgt[0]:
                self.set_goal("is fighting for its life")
            else:
                self.set_goal("is hunting in " + self.area_of(self.room))
            self.fight(*tgt)
            return
        if self.round_heal():
            return
        if self.hp < 0.7 * self.maxhp:
            self.rest()
            return
        if self.round_trip():
            return
        # a light first: landed in Blackmoor for one (10:08 on 11-18), favor
        # farming walked it home before the shop, and it paid a second fare
        if "light" in getattr(self, "empty_slots", set()) and self.need_favor() and self.light_trip():
            return
        if self.need_favor() and self.farm_favor():
            return
        # explore: nearest room with an unexplored exit
        here = self.map.frontier(self.room, self.level)
        if here:
            self.set_goal("is exploring " + self.area_of(self.room, "uncharted lands"))
            d = random.choice(here)
            self.move(d)
            return
        path = self.map.path_to(self.room, lambda rid: bool(self.map.frontier(rid, self.level)),
                                self.level)
        if path is not None:
            if path:
                self.set_goal("is exploring " + self.area_of(path[-1][1], "uncharted lands"))
            self.walk(path)
            return
        self.grind()

    def round_trip(self):
        """config rounds: an earner that comes back with its area's reset and has
        to be walked in on, each {"name", "room", "every" (s), "min_hp",
        "until_level", "out" (the step back out), "wait" (s)}. The Road Workers
        Camp foreman (rwcamp.are #8003: L69, 60d60+600 hp, 4d5+5 and a mace, no
        attack or defense flags, alone in a dead-end tent) is aggressive and
        invisible: no room line ever shows him, so nothing made him prey, and up
        in Ouranos the grind stays put. He pays the 1.3x cap (650k) until L66.
        Only on a mainland stay, with favor good and a scroll of return in hand.
        True if it walked or fought.

        Timing (db.c area_update): an area's age goes up each minute, it resets
        at 14 when no player is in it (15 with one) and starts again at 0-3. So
        an empty camp resets every 11-14 minutes and he is back at most 14
        minutes after any kill, usually much sooner. "every" 720 brings the bot
        back about 13 minutes after the kill; if he isn't there yet, our being
        there holds the reset to age 15, a minute or two off, so it waits at the
        door ("wait")."""
        rounds = self.cfg.get("rounds", [])
        if not rounds or self.fighting or not self.state.get("stay_start") \
                or self.map.fence is None or self.favor_low():
            return False
        seen = self.state.setdefault("rounds", {})
        going = self.__dict__.setdefault("round_walks", {})
        for r in rounds:
            name, room, every = r["name"], str(r["room"]), r.get("every", 900)
            if not self.round_live(r):
                continue
            due_in = every - (time.time() - seen.get(name, 0))
            if due_in > 0:
                # nearly due and already down on the ground: wait here rather
                # than climb. At 04:37:46 on 12-19 it flew up to Ouranos from a
                # rest in the cathedral and the round took it down again 8 s
                # later (a scroll of flying and 40 steps for nothing)
                here = (self.map.rooms.get(self.room) or {}).get("area")
                if due_in <= 150 and here and here not in self.cfg.get("rest_here_areas", []) \
                        and self.hp >= r.get("min_hp", 0.85) * self.maxhp \
                        and self.have(WANTS[1][1]) >= 1:
                    self.set_goal("is waiting to see " + r.get("mob", name))
                    self.read(timeout=min(due_in, 15))
                    return True
                continue
            # once on the way, only step()'s own 70% rest holds it up
            if not going.get(name):
                if self.have(WANTS[1][1]) < 1 or not self.round_ready(r):
                    continue
                if r.get("attack") and not self.fighting:
                    # warmed up first: with it cooled down the max read 1208,
                    # and at 16:18 on 12-25 "95%" let it start at 1186/1349
                    self.warm_up()
                if self.hp < r.get("min_hp", 0.85) * self.maxhp:
                    # "rest": a round whose fight wants full hp (the ninja
                    # leader takes a third of it) is slept for where we stand.
                    # Awake, the 70-95% left by step()'s own rest came back at
                    # a few hp a minute
                    if r.get("rest") and self.hp >= 0.7 * self.maxhp and not self.fighting \
                            and not getattr(self, "thirsty", False) \
                            and not getattr(self, "hungry", False):
                        self.set_goal("is resting up for " + r.get("mob", name))
                        self.rest()
                        return True
                    continue
            mark = (self.tnl, self.level, time.time())
            kw = (r.get("kw") or "").lower()

            def paid():
                # its kill since this call (config "kw": a word of its short
                # name); without one, any fight that paid: fillers pay 0, but
                # the Ouranos drunk starts his own fights on the way out
                if kw:
                    return getattr(self, "last_dead_at", 0) >= mark[2] \
                        and kw in (getattr(self, "dead_kind", "") or "")
                return self.level > mark[1] or (mark[0] is not None and self.tnl is not None
                                                and mark[0] - self.tnl >= BRAVE_PAID_XP)
            # "attack": a mob that doesn't swing first (and "recite": that is
            # invisible). Walk to "stage", the room next door, read the scroll
            # there, step in ("enter") and start the fight ourselves
            atk = r.get("attack")
            dest = (str(r.get("stage") or "") if atk else "") or room
            tail = []
            if self.room != room and self.room != dest:
                path = self.map.path_to(self.room, lambda rid: rid == dest, self.level)
                route = r.get("route") or {}
                if path is None and route.get("from") and dest not in self.map.rooms:
                    # never walked: "route" {"from": a mapped room, "steps":
                    # [directions]} leads on to the stage; move() maps it
                    start = str(route["from"])
                    path = [] if self.room == start else self.map.path_to(
                        self.room, lambda rid: rid == start, self.level)
                    tail = list(route.get("steps", [])) if path is not None else []
                going[name] = going.get(name, 0) + 1
                if path is None or (not path and not tail) or going[name] > 12:    # fights on the way cut walks short
                    log.info("round %s: %s #%s from #%s; again in 10 min", name,
                             "no way to" if not path else "walks keep stopping short of",
                             room, self.room)
                    going[name] = 0
                    seen[name] = time.time() - every + 600
                    continue
                # a drink on the way: the square's fountain is on the path down,
                # and thirst alone took it down from Ouranos at 00:23 on 12-19 (a
                # scroll of flying to come back, three minutes before a round)
                # ...not for a round that heals by potion: a fountain fills the
                # stomach to the brim and the fight's potions are refused
                if not r.get("potion_heal") and time.time() - getattr(self, "round_drank", 0) > 1200:
                    k = next((k for k, (_, rid) in enumerate(path)
                              if rid != room and rid in self.map.rooms
                              and self.water_source(rid) is not None), None)
                    if k is not None:
                        self.walk(path[:k + 1])
                        src = self.water_source(self.room) if self.room in self.map.rooms else None
                        if src and not self.fighting:
                            for _ in range(8):
                                t = self.cmd(f"drink {src[1]}").lower()
                                if re.search(r"not thirsty|too full|any more|you are full|"
                                             r"bloated|can't drink|can't find|not here", t):
                                    break
                            self.round_drank = time.time()
                        return True
                log.info("round %s: %d steps to #%s", name, len(path) + len(tail), dest)
                self.set_goal("is off to see " + r.get("mob", name))
                if path:
                    self.walk(path)     # he swings as we step in, and walk() fights it out
                if tail and not self.fighting and self.room == str(r["route"]["from"]):
                    for d in tail:
                        if self.fighting or not self.move(d):
                            log.info("round %s: the route stopped at #%s going %s", name, self.room, d)
                            break
                if self.room != dest:
                    return True
            if atk and self.room != room:
                # at the stage: the scroll, then in
                if self.room != dest or self.fighting:
                    return True
                if self.hp < r.get("min_hp", 0.85) * self.maxhp or self.round_full(r):
                    going[name] = 0     # hurt on the way: rest here first (above)
                    return True
                if not self.round_recite(r):
                    # (two failed readings at 14:48 on 12-25 cost ten minutes)
                    log.info("round %s: no scroll read at #%s; again in 2 min", name, self.room)
                    going[name] = 0
                    seen[name] = time.time() - every + 120
                    continue
                if room in self.map.rooms:
                    self.round_go(room)
                elif r.get("enter"):
                    self.move(r["enter"])
                if self.room != room:
                    return True
            going[name] = 0
            out = r.get("out")
            waited, t_in = 0, time.time()
            # how long to wait for him: to "back_by" seconds after his last kill
            # (an empty area resets at age 14 and starts again at 0-3, so 14
            # minutes and a tick at most), but at least "wait" and never over
            # 7 minutes. At 08:26 on 12-19 the flat 180 s ran out 14 min 57 s
            # after the kill, a minute short, and the next visit came 11 min on
            kills = self.state.setdefault("round_kills", {})
            deadline = max(t_in + r.get("wait", 0),
                           kills.get(name, 0) + r.get("back_by", 0) if kills.get(name) else 0)
            deadline = min(deadline, t_in + 420)
            # ...and wait outside his area ("wait_room"): a player in it holds
            # the reset back to age 15
            wr = str(r.get("wait_room") or "")
            aline = r.get("line") or r.get("mob", name)
            while True:
                if atk:
                    # `kill` is the look: "They aren't here" when he isn't back
                    # (or the scroll has run out). One that fled us before
                    # hates us and swings first
                    if not self.fighting and not paid() and self.room == room:
                        self.fight(aline, atk)
                    for _ in range(3):
                        if not self.fighting:
                            break
                        self.fight_loop(aline)      # fight_loop gives up at 180 s
                else:
                    # an aggressive mob swings on its own pulse: give it a moment
                    for _ in range(3):
                        if self.fighting or paid():
                            break
                        time.sleep(1.5)
                        self.cmd("look", expect=r"^Exits:|pitch black")
                    if self.fighting:
                        self.fight_loop(None)
                if paid() or self.fighting or self.room != room or time.time() >= deadline \
                        or self.hp < 0.7 * self.maxhp:
                    break
                # not back yet: wait outside (he finds a sleeper or a sitter
                # first), look in again
                if wr and wr in self.map.rooms:
                    if not self.round_go(wr):
                        break
                    waited += 1
                    self.read(timeout=15)
                    if atk and not self.round_recite(r):
                        break
                    if not self.round_go(room):
                        break
                elif out and out in REV:
                    if not self.move(out) or self.room == room:
                        break
                    waited += 1
                    time.sleep(15)
                    if not self.move(REV[out]) or self.room != room:
                        break
                else:
                    break
            seen[name] = time.time()
            empties = self.__dict__.setdefault("round_empty", {})
            if atk and self.state.get("last_flee", 0) >= t_in and not paid():
                # fled him: no more of it for "flee_pause" (round_ready), and
                # after two at one level, not until the next
                fl = self.state.setdefault("round_flees", {}).setdefault(name, {})
                fl["n"] = fl.get("n", 0) + 1 if fl.get("level") == self.level else 1
                fl["t"], fl["level"] = time.time(), self.level
                log.warning("round %s: fled at hp %d/%d (flee %d at L%d); no visits for %d h",
                            name, self.hp, self.maxhp, fl["n"], self.level,
                            r.get("flee_pause", 6 * 3600) // 3600)
                # fled the far way, into his own area: out by scroll, not back
                # through his room (a mob that was attacked hates, and swings
                # first next time)
                if not self.fighting and self.room != dest and self.room != room:
                    self.recite_return("fled %s away from the way out" % r.get("mob", name))
                self.save()
                return True
            if paid():
                kills[name] = time.time()
                empties[name] = 0
                log.info("round %s: fought in #%s%s, hp %d/%d", name, room,
                         " after %d looks in" % (waited + 1) if waited else "", self.hp, self.maxhp)
            else:
                # look again in 3 minutes, not a whole "every"; three empty
                # visits running and it goes back to the full gap
                empties[name] = empties.get(name, 0) + 1
                if empties[name] <= 3:
                    seen[name] = time.time() - every + r.get("retry", 180)
                log.info("round %s: nobody home in #%s (%d s, %d looks in)", name, room,
                         time.time() - t_in, waited + 1)
                # and wait for that outside his area, not on the way back to
                # Ouranos: at 11:11 on 12-19 it flew up and came down again two
                # minutes later for the second look
                if wr and wr in self.map.rooms and not self.fighting:
                    self.round_go(wr)
            # not a room to rest in: he comes back here, and a sleeper takes
            # double damage with no parry
            if out and not self.fighting and self.room == room:
                self.move(out)
            # "after": rooms a step or two off whose harmless mobs are worth
            # killing for the kill list alone. With 15 slots, a kind lives on it
            # 15 / (kinds killed each cycle - 15) cycles: at 16-17 kinds a cycle
            # the foreman reached x6 at 0.75 and the cleaner x10 by 02:37 on
            # 12-19. The camp's quartermaster (L36), Orarc (L6) and Loriaf (L14)
            # make it 19-20, about 3 cycles each, for half a minute a round.
            # pick_target fights them only while they are off the list
            for rid in map(str, r.get("after", [])):
                if self.fighting or self.hp < 0.7 * self.maxhp or rid not in self.map.rooms:
                    break
                if self.room != rid:
                    path = self.map.path_to(self.room, lambda x: x == rid, self.level)
                    if not path or len(path) > 12:
                        continue
                    self.walk(path, stop_for_mobs=False)
                    if self.room != rid:
                        break
                tgt = self.pick_target()
                if tgt:
                    self.fight(*tgt)
                    # fight() comes back when the kill's reply shows no fight yet
                    # (it starts a moment later): at 02:52 the walk on to the next
                    # tent met "you are still fighting" and the rest went unseen
                    for _ in range(3):
                        if self.fighting:
                            self.fight_loop(tgt[0])
                            break
                        time.sleep(1.0)
                        self.cmd("look", expect=r"^Exits:|pitch black")
            self.save()
            return True
        return False

    def round_go(self, dest):
        """A few steps between a round's room and its waiting room. walk() stops
        when the lantern burns out (they last ~30 min, and these rooms are
        dark): at 11:10 on 12-19 that ended a wait 49 s in as "nobody home".
        Light a spare and walk on, three tries."""
        for _ in range(3):
            if self.room == dest:
                return True
            if self.fighting:
                return False
            if getattr(self, "light_out", False):
                self.light_out = False
                self.worn_count()
                if "light" in getattr(self, "empty_slots", set()):
                    log.info("our light went out: lighting a spare")
                    self.light_trip()
            p = self.map.path_to(self.room, lambda x: x == dest, self.level)
            if not p or len(p) > 8:
                return False
            self.walk(p, stop_for_mobs=False)
        return self.room == dest

    def target_trip(self):
        """config targets: mobs the owner wants killed once, each
        {"mob": keyword, "room": vnum, "via": [vnum, dir]} (via: the door that
        leads in, for a room behind a locked door). Each is tried at most hourly;
        killed ones go in state targets_done. True if it walked or fought."""
        done = self.state.setdefault("targets_done", [])
        tried = self.state.setdefault("targets_tried", {})
        if self.hp < 0.9 * self.maxhp:
            return False
        if (self.worn or 0) < GEARED or not getattr(self, "wielding", True):
            return False    # rebuild first: Yigos killed it in its regear kit on 11-08
        # the light first: at 02:06 on 11-24 a light trip landed in Blackmoor and
        # this walked it 50 steps home (via #16835 west) to Yigos's locked door,
        # so the light trip paid a second 50 cp voyage for a 3 cp lantern
        if "light" in getattr(self, "empty_slots", set()):
            return False
        for t in self.cfg.get("targets", []):
            kw, room = t["mob"].lower(), str(t["room"])
            if kw in done or time.time() - tried.get(kw, 0) < 3600:
                continue
            vroom, vdir = (str(t["via"][0]), t["via"][1]) if t.get("via") else (room, None)
            if self.room not in (room, vroom):
                walks = self.__dict__.setdefault("target_walks", {})
                path = self.map.path_to(self.room, lambda rid: rid == vroom, self.level)
                walks[kw] = walks.get(kw, 0) + 1
                if not path or walks[kw] > 3:   # fights on the way cut walks short
                    walks[kw] = 0
                    tried[kw] = time.time()
                    log.info("target %s: no way to #%s from #%s", kw, vroom, self.room)
                    continue
                log.info("target %s: heading %d steps to #%s", kw, len(path), vroom)
                self.set_goal("is off to fight " + t["mob"])
                self.walk(path)
                return True
            self.__dict__.setdefault("target_walks", {})[kw] = 0
            tried[kw] = time.time()
            if self.room == vroom and vdir:
                # a locked door is blocked for levels: try it (and its key) now
                self.map.rooms[vroom]["blocked"].pop(vdir, None)
                self.move(vdir)
                if self.room != room:
                    log.info("target %s: can't get through %s from #%s to #%s",
                             kw, vdir, vroom, room)
                    return True
            return self.fight_target(kw)
        return False

    def fight_target(self, kw):
        """Attack the owner's target mob in this room unless it is clearly too
        strong. Marks it done on a win."""
        line = next((l for l in self.map.rooms[self.room]["things"]
                     if kw in l.lower() and "corpse" not in l.lower()), None)
        if not line:
            log.info("target %s: not in #%s now", kw, self.room)
            return False
        mkw = self.mob_keyword(line) or kw
        info = self.state["mob_lines"].get(line)
        stats = self.state["mob_stats"].get(line, {})
        need = kill_level(info, stats)
        if need is not None and need > self.level + 1:
            log.info("target %s: too strong yet (needs ~L%d)", kw, need)
            return False
        wins = stats.get("wins", 0)
        self.set_goal("is fighting " + kw.capitalize())
        self.fight(line, mkw)
        if self.state["mob_stats"].get(line, {}).get("wins", 0) > wins:
            self.state["targets_done"].append(kw)
            log.info("target %s: killed", kw)
            self.save()
        return True

    def armour_hunt(self):
        """Under-armoured (fewer than GEARED worn, or a slot empty that known loot
        fills): hunt mobs we have beaten often that drop armour, even ones that pay no experience, and wear what compare
        likes. After the 10:35 death on 11-07 it hunted naked (hitroll -7) and
        every mob paying experience was too strong, while orc sergeants (ring
        mail), the warleader (scale), hobgoblin sergeants (buckler) and Gorstal
        (iron helmet, and the black key) were easy kills. True if it acted."""
        if self.hp < 0.8 * self.maxhp:
            return False
        # also with GEARED items on: grind whatever fills an empty slot
        # (identify gave its wear location) until the kit is whole again
        short = self.worn_count() < GEARED
        empty = getattr(self, "empty_slots", set())
        ids = self.state.get("item_ids", {})
        bad = set(self.state.get("unwearable", []))
        mobs = {}       # mob name -> rooms it dropped armour in
        for name, by in self.state.get("loot", {}).items():
            info = ids.get(name, {})
            if name in bad or info.get("level", 0) > self.level or not (
                    info.get("type") == "armor" or ARMOUR_NAME.search(name)):
                continue
            if info.get("wear") not in empty and not (short and not info.get("wear")):
                continue
            for mob, d in by.items():
                mobs.setdefault(mob.lower(), set()).update(d.get("rooms", []))
        self.armour_mobs = set(mobs)

        def beaten(line):
            st = self.state["mob_stats"].get(line, {})
            return st.get("wins", 0) >= 3 and not st.get("deaths") \
                and st.get("flees", 0) * 5 <= st.get("wins", 0)

        def prey_line(rid):
            r = self.map.rooms[rid]
            if r["safe"] or r["danger_level"] >= self.level:
                return None
            return next((l for l in r["things"] if beaten(l) and any(
                is_mob_line(m, l) for m in mobs) and not raises(l)
                         and self.align_safe(l)), None)

        def raises(line):
            # lowering alignment: no kills that push it back up (below the cap)
            return self.align_hunting() and self.state.get("alignment", 0) < 1000 \
                and (self.align_pull(line) or 0) > 0
        line = prey_line(self.room)
        if line:
            kw = self.mob_keyword(line)
            if kw:
                self.set_goal("is hunting for armour")
                self.fight(line, kw)
                return True
        seen = self.__dict__.setdefault("armour_visits", {})
        rooms = {rid for rs in mobs.values() for rid in rs
                 if rid in self.map.rooms and time.time() - seen.get(rid, 0) > 1200}
        path = self.map.path_to(self.room, lambda rid: rid != self.room and (
            prey_line(rid) is not None or rid in rooms), self.level)
        if not path:
            return False
        target = path[-1][1]
        log.info("armour hunt: %d steps to #%s (empty: %s)", len(path), target,
                 " ".join(sorted(empty)) or "-")
        self.set_goal("is hunting for armour")
        self.walk(path)
        if self.room == target:
            seen[target] = time.time()
        return True

    def grind(self):
        """Nothing left to explore: go where beatable mobs were last seen."""
        def has_prey(rid, recheck=False):
            r = self.map.rooms[rid]
            town = self.town_open(rid)   # townsfolk only: good-sounding ones
            if rid == self.room or r["safe"] or (self.worn_out(rid) and not town) \
                    or r["danger_level"] >= self.level or self.strong_bystander(rid) \
                    or self.guard_in(rid):
                return False
            return any(self.prey_ok(line, recheck) and (not town or GOOD_HINT.search(line))
                       for line in r["things"])
        # an hour after a death, 15 minutes after a flee: may brave quarantined
        # rooms for unexplored exits (below). Hunting and patrols don't pass
        # through them: aggressive mobs there made each trip cost a flee (~14k xp)
        rested = time.time() - self.state.get("last_setback", 0) > 3600 \
            and time.time() - self.state.get("last_flee", 0) > 900 \
            and self.hp >= 0.9 * self.maxhp
        lvl = self.level
        # worn earners on a stay: kinds that are off the kill list, nearest
        # first, until the earners drop off it (see SWEEP_PAY)
        st = self.state
        if self.map.fence is not None and st.get("stay_start") and not self.favor_low() \
                and (self.stay_worn(SWEEP_PAY) or self.round_held()):
            if not st.get("worn_since"):
                st["worn_since"] = time.time()
                log.info("filler sweep: the stay's earners are worn: %s", self.worn_report())
            path = self.map.path_to(self.room, lambda rid: has_prey(rid) and any(
                self.filler_line(l) for l in self.map.rooms[rid]["things"]), lvl)
            if path and len(path) <= SWEEP_STEPS and self.mv >= 0.3 * self.maxmv:
                log.info("filler sweep: %d steps to #%s", len(path), path[-1][1])
                self.set_goal("is clearing its kill list")
                self.walk(path)
                return
        elif st.get("worn_since"):
            log.info("filler sweep done in %d min", (time.time() - st.pop("worn_since")) // 60)
        # config rest_here_areas that paid within the hour: stay put. On 12-18
        # the first Ouranos dwarf paid 517k for 128 hp, then the grind walked 28
        # steps down to the mainland after other mobs, and every way back up
        # costs a scroll of flying. Hunt the area, rest in it, look round it
        area = (self.map.rooms.get(self.room) or {}).get("area")
        # ...or while a config round is paying: from L60 the dwarves pay nothing,
        # and an hour after the last of them this lapsed, leaving the grind to
        # roam the mainland after 0-xp fillers between foreman rounds. Ouranos
        # stays the place to sleep between rounds (the camp's reset comes a
        # minute sooner with nobody in it)
        round_paid = any(self.round_live(r)
                         and time.time() - self.state.get("rounds", {}).get(r["name"], 0) < 3600
                         for r in self.cfg.get("rounds", []))
        if area and area in self.cfg.get("rest_here_areas", []) and not self.favor_low() \
                and (time.time() - self.state.get("paid_areas", {}).get(area, 0) < 3600
                     or round_paid):
            inside = lambda rid: (self.map.rooms.get(rid) or {}).get("area") == area
            path = self.map.path_to(self.room, lambda rid: inside(rid) and has_prey(rid), lvl)
            if path:
                log.info("grinding in %s: %d steps to #%s", area, len(path), path[-1][1])
                self.set_goal("is hunting in " + area)
                self.walk(path)
                return
            if self.hp < 0.95 * self.maxhp:
                self.set_goal("is resting in " + area)
                self.sleep_until_healed(idle=True)
                return
            looks = self.__dict__.setdefault("area_looks", {})
            if self.room:
                looks[self.room] = time.time()
            path = self.map.path_to(self.room, lambda rid: inside(rid) and rid != self.room
                                    and not self.map.rooms[rid]["safe"]
                                    and time.time() - looks.get(rid, 0) > 300, lvl)
            if path:
                self.set_goal("is looking round " + area)
                self.walk(path)
                if self.room:
                    looks[self.room] = time.time()
                return
            self.sleep_until_healed(idle=True)
            return
        # the race troubled by alignment 1000 keeps the mind a Supreme Entity
        # (hitroll -7): "fix the alignment by killing good things" (Gangien,
        # 11-10). Before the gear hunts, which took every step: mobs known to
        # lower it, then ones whose names sound good, then any not yet tried
        if self.align_hunting():
            for kind, test in (("known good", lambda l: (self.align_pull(l) or 0) < 0),):
                path = self.map.path_to(self.room, lambda rid: has_prey(rid) and any(
                    test(l) and self.prey_ok(l) for l in self.map.rooms[rid]["things"]), lvl)
                if path:
                    log.info("alignment hunt (%s): %d steps to #%s, alignment %d", kind,
                             len(path), path[-1][1], self.state.get("alignment", 0))
                    self.set_goal("is hunting good things")
                    self.walk(path)
                    return
            # sweep the streets of a town (or the rooms of a brave area) where
            # known-good prey was last seen, before waiting in good rooms:
            # Knat's citizens wander between safe shops and guarded streets, so
            # the map rarely shows one where it may be fought (11-12)
            areas = self.good_areas()
            if areas:
                swept = self.__dict__.setdefault("swept", {})
                if self.room:
                    swept[self.room] = time.time()
                path = self.map.path_to(self.room, lambda rid: rid != self.room
                                        and self.sweep_room(rid, areas), lvl)
                if path and len(path) <= 60:
                    log.info("alignment hunt (sweep): %d steps to #%s, alignment %d",
                             len(path), path[-1][1], self.state.get("alignment", 0))
                    self.set_goal("is hunting good things")
                    self.walk(path)
                    if self.room:
                        swept[self.room] = time.time()
                    return
            # where good prey was killed before (the children in #10552): wait
            # there for it to come back, at most 20 minutes since the last kill
            # (the ship back costs 50 cp), else head back when not seen lately
            good_rooms = self.state.get("good_rooms", {})
            visits = self.__dict__.setdefault("good_visits", {})
            # wait from the last good kill or from arriving: on 11-12 it landed,
            # found no children, patrolled off into Arravale's Crow Marsh and died
            if self.room in good_rooms and not self.near_danger() and time.time() - max(
                    good_rooms[self.room], visits.get(self.room, 0)) < 1200:
                self.set_goal("is waiting for good prey to come back")
                # look first: resting never refreshed the room, so children that
                # came back mid-wait went unseen (#10552, 15:03-15:15 on 11-12)
                self.localize()
                tgt = self.pick_target()
                if tgt:
                    self.fight(*tgt)
                    return
                self.sleep_until_healed(idle=True)
                return
            # back to one still in its waiting window (it left #10552 for a drink
            # on 11-11, then sailed home), or one not visited for 15 minutes
            path = self.map.path_to(self.room, lambda rid: rid in good_rooms and rid != self.room
                                    and (time.time() - good_rooms[rid] < 1200
                                         or time.time() - visits.get(rid, 0) > 900), lvl)
            if path:
                log.info("alignment hunt: %d steps back to good prey at #%s, alignment %d",
                         len(path), path[-1][1], self.state.get("alignment", 0))
                self.set_goal("is hunting good things")
                self.walk(path)
                if self.room == path[-1][1]:
                    # the wait runs from the last good kill, not from arriving: that
                    # bump kept it waiting in Knat (#80001) for an hour on 11-12
                    visits[self.room] = time.time()
                return
            # good-sounding and untried ones only close by: on 11-11 it landed in
            # Blackmoor for the children and set off 53 steps for Knat instead,
            # through Blackmoor's streets, and died at #16891
            for kind, test in (("good-sounding", lambda l: GOOD_HINT.search(l)),
                               ("untried", lambda l: self.align_pull(l) is None
                                and self.state.get("alignment", 0) >= 1000)):
                path = self.map.path_to(self.room, lambda rid: has_prey(rid) and any(
                    test(l) and self.prey_ok(l) for l in self.map.rooms[rid]["things"]), lvl)
                if path and len(path) <= 25:
                    log.info("alignment hunt (%s): %d steps to #%s, alignment %d", kind,
                             len(path), path[-1][1], self.state.get("alignment", 0))
                    self.set_goal("is hunting good things")
                    self.walk(path)
                    return
            # nothing good on foot: sail where good prey was seen (the children
            # in #10552 are 26 steps from Blackmoor) once kills have paid the fare
            # ("it can kill enough mobs to get the 200 copper", Gangien 11-10)
            def good_room(rid):
                r = self.map.rooms[rid]
                if rid in good_rooms:
                    return True
                return not r["safe"] and r["danger_level"] < lvl \
                    and (not self.worn_out(rid) or self.town_open(rid)) \
                    and not self.strong_bystander(rid) and any(
                        ((self.align_pull(l) or 0) < 0 or GOOD_HINT.search(l))
                        and self.prey_ok(l) for l in r["things"])
            # fed and watered first: from #10552 the nearest water is Hilorex's
            # fountain by the one-way road home, so thirst ended each wait with
            # another fare (11-12)
            fare_cp = min([f.get("copper", 50) for f in self.state.get("fares", {}).values()] or [50])
            if not self.saving_for_fare() and self.state.get("copper", 0) >= fare_cp + 20 \
                    and time.time() - getattr(self, "last_fill", 0) > 900:
                both = lambda rid: self.water_source(rid) is not None and self.is_food_room(rid)
                path = self.map.path_to(self.room, both, lvl)
                if path is not None and len(path) <= 40:
                    if path:
                        self.walk(path, stop_for_mobs=False)
                    if both(self.room or ""):
                        self.fill_up()
                    self.last_fill = time.time()
            if not self.saving_for_fare() \
                    and self.try_voyage(want=good_room):
                log.info("alignment hunt: sailed toward good prey")
                return
            if self.state.get("alignment", 0) < 1000 and not self.saving_for_fare():
                # nothing good to reach and below the cap: wandering only gets it
                # attacked (ravens in the tropical forest took 810 back to 1000 on
                # 11-12, in self-defence). Rest somewhere safe instead
                self.set_goal("is waiting somewhere safe")
                if not self.is_haven(self.room or ""):
                    path = self.map.path_to(self.room, self.is_haven, self.level)
                    if path and len(path) <= 60:
                        self.walk(path, stop_for_mobs=False)
                        return
                self.sleep_until_healed(idle=True)
                return
        # once an hour, even with easy prey about, go and re-rate mobs from
        # lower levels: tougher mobs pay more experience
        # config recheck_areas (newly opened areas): every 10 minutes while
        # mobs there still need rating, else hourly
        gap = 600 if self.cfg.get("recheck_areas") and getattr(self, "recheck_pri", True) else 3600
        if time.time() - self.state.get("last_recheck", 0) > gap:
            self.state["last_recheck"] = time.time()
            if self.recheck_trip(has_prey, lvl):
                return
        # the gear mobs count as prey on the way (prey_ok): set them first
        wants = self.weapon_wanted()
        self.weapon_mobs = {w[1].lower() for w in wants}
        # a much better weapon lies on a floor we can reach: go and pick it up
        if self.fetch_floor_weapon():
            return
        if self.light_trip():
            return
        if self.mainland_trip():
            return
        # the 20-minute wait after an 8-hour stay: rest here rather than patrol.
        # At 07:33 on 11-29 the home patrol fell into the Rock Tunnel pit (#90606),
        # missed the 07:39 sailing and read two scrolls; it sailed at 08:10
        st = self.state
        if not self.on_mainland() and "hours up" in (st.get("stay_end_why") or "") \
                and time.time() - st.get("stay_ended", 0) < MAINLAND_MAX_REST \
                and not self.favor_low() and not self.need_favor():
            self.set_goal("is resting before sailing back")
            self.sleep_until_healed(idle=True)
            return
        # prey in config brave_areas before the gear hunts: at L23 nothing else
        # pays, and the armour hunt walked it to #1681 every 20 minutes (11-14)
        brave = set(self.brave_areas())
        if brave:
            path = self.map.path_to(
                self.room, lambda rid: self.map.rooms[rid].get("area") in brave and has_prey(rid), lvl)
            if path:
                log.info("grinding: brave area prey, %d steps to #%s", len(path), path[-1][1])
                self.set_goal("is hunting in " + (self.map.rooms[path[-1][1]].get("area") or "the sewers"))
                self.walk(path)
                return
        if self.armour_hunt():
            return
        # a much better weapon than ours drops from a mob we can beat: hunt it
        # the first with the mob in sight or a kill room not looked at lately
        for want in wants:
            mob = want[1].lower()
            # natives wander: also look where it was killed before, each such
            # room at most every 20 minutes
            seen = self.__dict__.setdefault("weapon_visits", {})
            dropped = {rid for rid in self.state.get("loot", {}).get(want[0], {})
                       .get(want[1], {}).get("rooms", [])
                       if rid in self.map.rooms and time.time() - seen.get(rid, 0) > 1200
                       and self.map.rooms[rid]["danger_level"] < lvl}
            path = self.map.path_to(
                self.room, lambda rid: has_prey(rid) and any(
                    is_mob_line(mob, t) for t in self.map.rooms[rid]["things"]),
                lvl) or self.map.path_to(self.room, lambda rid: rid in dropped, lvl)
            if path:
                target = path[-1][1]
                log.info("grinding: hunting %s for %s, %d steps", want[1], want[0], len(path))
                self.set_goal("is hunting for " + want[0])
                self.walk(path)
                # only a room reached counts as looked at: walks cut short by a
                # fight on the way had it touring all nine weapon mobs without
                # arriving at one. Three tries, then it counts anyway
                tries = self.__dict__.setdefault("weapon_tries", {})
                tries[target] = tries.get(target, 0) + 1
                if self.room == target or tries[target] >= 3:
                    seen[target] = time.time()
                    tries[target] = 0
                return
        # hunt in the areas picked for our level first (config hunt_areas)
        areas = set(self.cfg.get("hunt_areas", []))
        path = self.map.path_to(
            self.room, lambda rid: self.map.rooms[rid].get("area") in areas and has_prey(rid),
            lvl) if areas else None
        path = path or self.map.path_to(self.room, has_prey, lvl)
        # the way back up costs a scroll of return (23 cp) or a prayer (~450 favor,
        # liked -> tolerated). Without a scroll, only from "respected" up: two
        # prayed exits on 11-17 took favor respected -> tolerated in 35 minutes
        # and each cost about two hours of sacrifices to win back
        # two scrolls (a recite can fail: "Nothing seems to happen...") or one and
        # favor to spare. At 06:50 on 11-18 the only scroll failed below the drop
        # and hunger made it pray at 07:06: respected -> tolerated
        exit_paid = self.have(WANTS[1][1]) >= 2 or (
            self.have(WANTS[1][1]) >= 1 and (self.favor_rank() or 0) >= self.favor_rank("respected"))
        if not path and self.recall_ready() and not self.need_favor() and exit_paid:
            # prey below a one-way drop (the lower Rock Tunnel Sewers): jump
            # down and pray our way back out when it's hunted clean
            path = self.map.path_to(self.room, has_prey, lvl, drops=True)
            # packed first, as for the patrol below (this path only exists when
            # the prey can't be reached without the drop): this way down skipped
            # provisioning at 09:57 on 11-19
            if path and self.provision_below():
                return
            if path:
                log.info("grinding: taking a one-way drop to reach prey; will recall out")
        if path:
            log.info("grinding: heading %d steps to mobs", len(path))
            self.set_goal("is hunting in " + self.area_of(path[-1][1]))
            self.walk(path)
            return
        # mobs too tough a few levels ago may be fair game now: go and look
        if self.recheck_trip(has_prey, lvl):
            return
        # brave areas (the sewers) are where the experience is: patrol only
        # them, each room again after 10 minutes, and rest when all are fresh.
        # On 11-14 it sailed off to patrol the Upper Reaches of Apshai (0 xp)
        # for most of an hour, using two return scrolls to get back
        brave = set(self.brave_areas())
        brave_rooms = [rid for rid, r in self.map.rooms.items() if r.get("area") in brave]
        # sewers hunted dry: leave them (from below the drop by scroll) and fall
        # through to the voyage and the patrols of other areas
        dry = bool(brave_rooms) and not self.favor_low() and self.brave_dry()
        if dry:
            rec = self.state.get("recall_room")
            if rec and self.room in brave_rooms and self.map.path_to(
                    self.room, lambda rid: rid == rec, lvl, loose=True) is None \
                    and self.recite_return("brave areas dry, below the drop"):
                return
        if brave_rooms and not self.favor_low() and not dry \
                and self.map.path_to(self.room, lambda rid: rid in brave_rooms, lvl) is not None:
            def brave_stale(rid):
                r = self.map.rooms[rid]
                return r.get("area") in brave and rid != self.room and not r["safe"] \
                    and r["danger_level"] < lvl and time.time() - r.get("seen_at", 0) > 600
            path = self.map.path_to(self.room, brave_stale, lvl)
            if path and self.mv >= 0.3 * self.maxmv:
                log.info("patrolling: %d steps to #%s", len(path), path[-1][1])
                self.set_goal("is waiting for prey in " + self.area_of(path[-1][1]))
                self.walk(path)
                return
            # the brave rooms below a one-way drop (the lower sewers' lizardmen,
            # ~11k each) are only seen by going down, so once hunted clean the map
            # showed them empty for good: on 11-17 it rested 52 times in two hours
            # with one kill. Look again once they've had 45 minutes to repopulate,
            # when the way back up is paid for (a scroll, or favor from respected)
            if exit_paid and self.recall_ready() and not self.need_favor() \
                    and self.hp >= 0.9 * self.maxhp and self.mv >= 0.5 * self.maxmv:
                upper = set()
                self.map.path_to(self.room, lambda rid: upper.add(rid) and False, lvl)
                def low_stale(rid):
                    r = self.map.rooms[rid]
                    return rid not in upper and r.get("area") in brave and not r["safe"] \
                        and r["danger_level"] < lvl and time.time() - r.get("seen_at", 0) > 2700
                # only while something seen down there still pays: with the
                # lizardmen at the kill cap (11-17, 18:39-20:22) three trips
                # each cost a scroll and found nothing worth killing
                below = [l for rid, r in self.map.rooms.items()
                         if rid not in upper and r.get("area") in brave and not r["safe"]
                         and r["danger_level"] < lvl and not self.strong_bystander(rid)
                         for l in r["things"] if (self.state["mob_lines"].get(l) or {}).get("kw")]
                # mobs that also roam the upper rooms (rat ghosts, wraiths) don't
                # justify the trip: they come up to be fought anyway
                up_lines = {l for rid in upper for l in self.map.rooms[rid]["things"]}
                below = [l for l in below if l not in up_lines]
                # but only a capped money-maker blocks it: rats that aren't prey
                # (mischievous rats) were all the map showed once the lizardmen
                # were killed, and from 14:37 to 16:29 on 11-18 it rested upstairs
                # with favor liked, two scrolls and the lizardmen off the list
                if below and not any(self.prey_ok(l) for l in below) \
                        and any(self.pays_nothing(l) for l in below):
                    low_stale = lambda rid: False
                path = self.map.path_to(self.room, low_stale, lvl, drops=True)
                if path and self.provision_below():
                    return
                if path:
                    log.info("patrolling below the drop: %d steps to #%s; will read a scroll out",
                             len(path), path[-1][1])
                    self.set_goal("is waiting for prey in " + self.area_of(path[-1][1]))
                    self.walk(path)
                    return
            # below the drop with nothing to fight for 20 minutes: read a scroll out
            # (23 cp). From 03:06 to 04:02 on 11-18 it patrolled the empty lower
            # sewers until hunger sent it up, with alignment at 51 and wraiths
            # (~12k) fair game upstairs
            rec = self.state.get("recall_room")
            if rec and self.room in brave_rooms and self.map.path_to(
                    self.room, lambda rid: rid == rec, lvl, loose=True) is None:
                since = max(self.__dict__.setdefault("below_idle", time.time()),
                            getattr(self, "last_dead_at", 0))     # a kill restarts it
                if time.time() - since > 1200 and self.recite_return("nothing below the drop"):
                    self.__dict__.pop("below_idle", None)
                    return
            else:
                self.__dict__.pop("below_idle", None)
            # a money-maker at the kill cap pays again only after other kinds
            # die: look for them outside the sewers too (rooms not seen for
            # PATROL_GAP). The sewer-only patrol rested 43 times in two hours
            # on 11-17 with the lizardmen 3 kinds short of coming off the list
            if self.rotation_wanted() and self.mv >= 0.5 * self.maxmv:
                def rot_stale(rid):
                    r = self.map.rooms[rid]
                    return rid != self.room and not r["safe"] and r["danger_level"] < lvl \
                        and r.get("area") not in brave and not self.worn_out(rid) \
                        and time.time() - r.get("seen_at", 0) > PATROL_GAP
                path = None
                for h in self.cfg.get("hunt_areas", []):
                    path = self.map.path_to(self.room, lambda rid: rot_stale(rid) and h in (
                        self.map.rooms[rid].get("area") or ""), lvl)
                    if path:
                        break
                path = path or self.map.path_to(self.room, rot_stale, lvl)
                if path and len(path) <= 80:
                    log.info("rotation patrol (a money-maker is at the kill cap): %d steps to #%s",
                             len(path), path[-1][1])
                    self.set_goal("is looking for new prey in " + self.area_of(path[-1][1]))
                    self.walk(path)
                    return
            log.info("nothing to explore or hunt; resting while mobs respawn")
            self.set_goal("is resting while mobs respawn")
            self.sleep_until_healed(idle=True)
            return
        # not while short of favor: at 14:08 on 11-18 it sailed to explore
        # Blackmoor's newly opened (L24) rooms, and on landing favor farming
        # walked it 50 steps home through Breaker's building: 50 cp for nothing
        # a capped stay's rotation just finished on the mainland (mid-tick, so
        # update_fence hasn't seen it): start the next stay here, not sail home
        # to explore (08:23 on 12-04: home and straight back, ~11 min)
        if self.on_mainland() and not self.state.get("stay_start") \
                and self.state.get("stay_end_capped") and not self.rotation_wanted():
            self.update_fence()
            if self.state.get("stay_start"):
                return
        if not self.need_favor() and self.try_voyage():
            log.info("sailed to explore")
            return
        if self.try_gates():
            return
        if self.take_portal():
            return
        if self.leave_closed_range():
            return
        # mobs respawn where we can't see them: patrol rooms not looked at lately
        # on a stay, rooms of areas that paid in the last 2 hours are looked at
        # again after PAID_PATROL_GAP: High Magus Tower's clerk came back every
        # 7-8 minutes (07:25, 07:32, 07:40 on 11-28), while the 30-minute gap
        # had it resting "nothing to hunt" for half an hour at a time
        # By room, not area, from 12-02: Arravale's 100+ rooms all on the
        # 8-minute gap kept it walking Arravale and the tower (mv spent, then
        # rested) while only the boar's rooms paid, and the Sanctuary went
        # unseen 3 hours. Rooms where a fight paid 3k+, and those within 2
        # steps (mobs wander), get the short gap
        paid = {a for a, t in self.state.get("paid_areas", {}).items()
                if time.time() - t < 7200} if self.map.fence is not None else set()
        near = set()
        if self.map.fence is not None:
            pr = self.state.setdefault("paid_rooms", {})
            for k in [k for k, t in pr.items() if time.time() - t > 7200]:
                del pr[k]
            frontier = [k for k in pr if k in self.map.rooms]
            near = set(frontier)
            for _ in range(2):
                frontier = [t for k in frontier for t in self.map.rooms[k]["exits"].values()
                            if t and t != "X" and t in self.map.rooms and t not in near]
                near.update(frontier)

        # first_areas (the Sands) only while we're still firmly evil: their
        # earners are -1000 and align_compute moves us toward the victim, slowly
        # (1/20) from -1000 but by a quarter of the gap inside +-350. On 12-11 the
        # Sands took it from -1000 to +508: race trouble, mental state ~-100, and
        # two hurt flees (06:50, 07:17). Outside them the filler kills (Arravale's
        # good townsfolk) bring it back down
        # ...and never without a scroll of return: at 04:14 on 12-12 it had none
        # ("You do not have that scroll."), rested hurt in the Sands, and died
        # (75; favor loved -> honored). The scroll trip refills them
        no_scroll = self.have(WANTS[1][1]) < 1
        if no_scroll and not getattr(self, "noscroll_logged", False):
            log.info("no scroll of return: the first_areas are off until we buy one")
        self.noscroll_logged = no_scroll
        sands_off = set(self.cfg.get("first_areas", [])) \
            if self.state.get("alignment", -1000) > self.cfg.get("first_areas_max_align", -350) \
            or no_scroll else set()

        def stale(rid):
            r = self.map.rooms[rid]
            gap = PAID_PATROL_GAP if rid in near else PATROL_GAP
            return rid != self.room and not r["safe"] and r["danger_level"] < self.level \
                and not self.worn_out(rid) and time.time() - r.get("seen_at", 0) > gap \
                and not (dry and r.get("area") in brave) and r.get("area") not in sands_off
        # the hunt areas first, however far: patrolling the nearest stale
        # rooms kept it among Arravale's 0-200 xp newbie students for an hour
        # while Lost Civilization's crawlers and shriekers (1-2.5k) were 59 steps off
        path = None
        # on a mainland stay, areas where kills paid 3k+ first, most recent
        # first: on 11-28 the stay patrolled Arravale and Shadow Wood for 20
        # minutes (0 xp) while High Magus Tower, 6-18k a kill, went unseen 7 hours
        hunt = self.cfg.get("hunt_areas", [])
        if self.map.fence is not None:
            # seeded with the tower, which paid before areas were recorded
            paid = self.state.setdefault("paid_areas", {"High Magus Tower": 1795850000.0})
            # config first_areas before them: at L46 the tunnels' trapper (~30k,
            # fuzzed L36) kept them the most recently paid, so the Sands of Fire
            # (aggressive L42-46 mobs that come to us, 270-470k a fight at L41)
            # were never reached (12-11)
            first = [a for a in self.cfg.get("first_areas", []) if a not in sands_off]
            hunt = first + [a for a in sorted(paid, key=lambda a: -paid[a]) if a not in first] + hunt
        for h in hunt:     # in the order listed: best first
            path = self.map.path_to(self.room, lambda rid: stale(rid) and h in (
                self.map.rooms[rid].get("area") or ""), lvl)
            if path:
                break
        path = path or self.map.path_to(self.room, stale, lvl)
        if path and self.mv >= 0.5 * self.maxmv:
            log.info("patrolling: %d steps to #%s", len(path), path[-1][1])
            self.set_goal("is waiting for prey in " + self.area_of(path[-1][1]))
            self.walk(path)
            return
        # rooms to patrol but legs too tired, or a mainland stay with nothing
        # in reach: rest. Falling through sent it braving and unsticking, and at
        # 00:47 on 11-28 (mv 161/425, on a stay) unstick walked into the Fields
        # of the Jihad and it died
        if path or self.map.fence is not None:
            # never rest in rooms shut after a flee: at 18:04 on 12-16 a sandstorm
            # moved it into #6451, shut four minutes before (lamia), and it rested
            # there until the lamia came back at 18:07 (a second flee, ~178k).
            # Resting elsewhere in the Sands pays (7 attackers won, 2 fled)
            shut = {rid for e in self.state.get("reopen", []) for rid in e["rooms"]}
            if self.room in shut and self.mv >= 0.2 * self.maxmv:
                out = self.map.path_to(self.room, lambda rid: rid not in shut
                                       and self.map.rooms[rid]["danger_level"] < self.level,
                                       self.level + FLEE_SLACK + 1)
                if out:
                    log.info("resting room #%s was shut after a flee: %d steps out first",
                             self.room, len(out))
                    self.walk(out)
                    return
            log.info("nothing to hunt%s; resting while mobs respawn",
                     " on the mainland" if self.map.fence is not None else " (legs tired)")
            self.set_goal("is resting while mobs respawn")
            self.sleep_until_healed(idle=True)
            return
        # accept rooms quarantined up to our own level to reach what's left,
        # but not fresh from a death or hurt: that's how the next death happens
        has_frontier = lambda rid: bool(self.map.frontier(rid, self.level))
        # at most once every 3 hours: the exits left are where things went wrong
        # (L18: two braves in half an hour, a flee at the orc sergeant, then a
        # death in the rat burrows' Pack room that also cost the corpse)
        rested = rested and time.time() - self.state.get("last_brave", 0) > 3 * 3600
        # never while favor is being rebuilt: braving and unsticking walked it
        # into Orc Holdings at 08:39 on 11-21 while farming favor; blinded,
        # cursed for 1078 ticks (no scroll of return), a flee at #3168, then a
        # supplicate recall
        farming = self.favor_low()
        rested = rested and not farming
        # rooms rated up to our own level only: at + 2 it braved Tunnels under
        # Orborlon (rated 24) at L23 and a cave fisher killed it, war spear and all
        path = self.map.path_to(self.room, has_frontier, self.level + 1) if rested else None
        if path:
            self.state["last_brave"] = time.time()
            log.info("stuck: braving quarantined rooms, %d steps to unexplored exit", len(path))
            self.set_goal("is braving danger to explore " + self.area_of(path[-1][1]))
            self.walk(path, stop_for_mobs=False)
            return
        if self.escape_trap() or self.escape_pocket():
            return
        if not farming and self.unstick():
            return
        # not during a mainland stay: the fence hides the trainer at home, and at
        # 00:24 on 11-28 that read a scroll for "sealed in" in Shadow Wood
        if self.map.fence is None \
                and self.map.path_to(self.room, self.is_trainer, self.level) is None \
                and self.recite_return("sealed in"):
            return
        if self.escape_by_air():
            return
        if self.search_hidden():
            return
        if all(t == "X" for t in self.map.rooms[self.room]["exits"].values()) \
                and (self.recite_return("no way out of here")
                     or self.supplicate_recall("no way out of here")):
            return
        log.info("nothing to explore or hunt; resting while mobs respawn")
        self.set_goal("is resting while mobs respawn")
        self.rest(idle=True)

    def recheck_trip(self, has_prey, lvl):
        """Walk to the nearest mob rated at a lower level, to `consider` it again.
        Rooms in config recheck_areas come first: the nearest stale rating is
        usually 0-xp town folk, one room an hour."""
        # not while a config round runs: the stay has its earner, and at 12:42 on
        # 12-25 a re-rating target on the Blackmoor side and the grind's on the
        # Elaevyan side took the boat six times in four minutes
        if any(self.round_live(r) for r in self.cfg.get("rounds", [])):
            return False
        pri = set(self.cfg.get("recheck_areas", []))
        path = None
        if pri:
            path = self.map.path_to(self.room, lambda rid: self.area_of(rid, "") in pri
                                    and has_prey(rid, True), lvl)
            self.recheck_pri = bool(path)
        if not path:
            path = self.map.path_to(self.room, lambda rid: has_prey(rid, True), lvl)
        if not path:
            return False
        for line in self.map.rooms[path[-1][1]]["things"]:
            if self.prey_ok(line, recheck=True):
                self.state.setdefault("rechecked", {})[line] = time.time()
        log.info("re-rating mobs seen at lower levels: %d steps", len(path))
        self.set_goal("is sizing up the mobs of " + self.area_of(path[-1][1]) if path
                      else "is sizing up the mobs here")
        self.walk(path)
        return True

    # ---------------------------------------------------------------- bank
    def is_bank(self, rid):
        # a banker NPC ("Laris, the Banker, sits behind the desk."), not the room
        # name: there's an "embankment" and the ruins of an ancient bank
        return any(BANK_RE.search(t) for t in self.map.rooms.get(rid, {}).get("things", []))

    def bank_balance(self):
        """`gold` shows what's in the bank: keep its text and value in state."""
        t = PROMPT_RE.sub("", self.cmd("gold", timeout=5)).strip()
        self.state["bank_text"] = t[:300]
        # only the "In the bank :" part: the purse and "Total" lines came first, so
        # 100 cp carried + 100 total + 4 banked read as 204 in the bank (11-11)
        bank = re.search(r"In the bank\s*:(.*)", t, re.I | re.S)
        vals = re.findall(r"([\d,]+)\s*(?:in\s+)?(platinum|gold|electrum|silver|copper|pp|gp|ep|sp|cp)\b",
                          bank.group(1) if bank else t, re.I)
        if vals:
            self.state["bank_cp"] = sum(int(n.replace(",", "")) * COIN_VALUE[u.lower()] for n, u in vals)
        log.info("bank: %s", t.replace("\n", " / ")[:150])
        return t

    def bank_cmd(self, verb, n, unit):
        """deposit/withdraw some coins, trying the likely syntaxes; True if it worked."""
        for c in (f"{verb} {n} {unit}", f"{verb} {n} {COIN_WORD.get(unit, unit)}", f"{verb} {n}"):
            t = PROMPT_RE.sub("", self.cmd(c, timeout=5)).strip()
            log.info("%s -> %s", c, t.replace("\n", " / ")[:120])
            low = t.lower()
            if t and not any(w in low for w in ("huh?", "syntax", "usage", "what?", "you can't",
                                                "you don't have", "you do not have", "no bank",
                                                "isn't enough", "not enough")):
                return True
        return False

    def bank_trip(self):
        """Every 10 minutes: carrying more than we need and a bank is near, so
        deposit the extra before adventuring on."""
        # carrying a lot: look every minute, not every 10. Knat's bank is behind
        # quarantined streets, and the stops in Blackmoor (the other bank) last 2-3
        # minutes, so the 10-minute gap missed them while mischievous rats in the
        # lower sewers silently took 2672 cp down to 1201 as it slept (11-17)
        gap = 60 if self.state.get("copper", 0) >= BANK_KEEP + 300 else 600
        # in a town with a bank (Blackmoor): every tick. At 09:47 on 11-17 it
        # landed, bought lanterns 50 s after the last look, and walked home with
        # 909 cp in the same tick
        here = (self.map.rooms.get(self.room or "") or {}).get("area")
        if gap == 60 and here and any((self.map.rooms.get(b) or {}).get("area") == here
                                      for b in self.state.get("banks", [])):
            gap = 0
        if time.time() - getattr(self, "last_bank", 0) < gap:
            return False
        self.last_bank = time.time()
        banks = self.state.setdefault("banks", [])
        for rid in self.map.rooms:
            if rid not in banks and self.is_bank(rid):
                banks.append(rid)
                log.info("bank found: #%s %s", rid, self.map.rooms[rid]["name"])
        # the price of gear still to buy stays in the purse: counting it here
        # too, or at 15:12 on 12-01 (745 cp, 588 held for Mistwood's L37 gear)
        # it stood at Blackmoor's bank finding nothing to deposit, every tick,
        # for an hour, and the stay ended dry
        hold = sum(cp for _, _, cp in self.gear_todo())
        if self.state.get("copper", 0) < BANK_KEEP + 300 + hold:
            return False
        path = self.map.path_to(self.room, lambda rid: rid in banks, self.level)
        if not banks or path is None or len(path) > 60:
            return False
        bank = path[-1][1] if path else self.room
        self.state["bank_room"] = bank
        self.set_goal("is banking its coins")
        if not self.goto(lambda rid: rid == bank, why="bank") or self.room != bank:
            return False
        self.bank_balance()
        coins = self.coins_by_type()
        put = False
        for unit in ("pp", "gp", "ep", "sp"):
            if coins.get(unit):
                put = self.bank_cmd("deposit", coins[unit], unit) or put
        # keep the price of armour still to buy: banked on landing in Blackmoor,
        # the 744 cp withdrawn for it left the gear trip with 300
        spare = coins.get("cp", 0) - BANK_KEEP - hold
        if spare > 0:
            put = self.bank_cmd("deposit", spare, "cp") or put
        self.bank_balance()
        self.coins()
        if not put:
            # nothing went in: don't come back for 10 minutes, and let this
            # tick go on (returning True every tick is what looped at 15:12)
            self.last_bank = time.time() + 600
            return False
        return True

    def withdraw(self, need_cp):
        """Fetch need_cp copper from the bank, if one is reachable."""
        banks = set(self.state.get("banks", [])) | {self.state.get("bank_room")}
        if not self.state.get("bank_cp"):
            return False
        # never ask for more than it holds: "does not have that much money"
        need_cp = min(need_cp, self.state["bank_cp"])
        # the nearest bank: one account serves them all
        path = self.map.path_to(self.room, lambda rid: rid in banks, self.level)
        if path is None:
            return False
        bank = path[-1][1] if path else self.room
        if not self.goto(lambda rid: rid == bank, why="bank") or self.room != bank:
            return False
        ok = self.bank_cmd("withdraw", need_cp, "cp")
        self.bank_balance()
        self.coins()
        return ok

    def coins_by_type(self):
        t = self.cmd("worth", expect=r"PP:")
        return {u.lower(): int(n.replace(",", ""))
                for u, n in re.findall(r"\b(CP|SP|EP|GP|PP):\s*([\d,]+)", t)}

    def coins(self):
        """Coins carried, by type, from `worth` (e.g. {'cp': 1014, 'ep': 0, ...})."""
        t = self.cmd("worth", expect=r"PP:")
        coins = {u.lower(): int(n.replace(",", ""))
                 for u, n in re.findall(r"\b(CP|SP|EP|GP|PP):\s*([\d,]+)", t)}
        if coins:   # a garbled/missed `worth` must not zero our money
            self.state["copper"] = sum(COIN_VALUE[u] * n for u, n in coins.items())
        for key, pat in (("alignment", r"Alignment:\s*(-?\d+)"), ("hitroll", r"Hitroll:\s*(-?\d+)")):
            v = re.search(pat, t)
            if v:
                self.state[key] = int(v.group(1))
        m = re.search(r"Favor:\s*(\S+)", t)
        if m:
            word = m.group(1)
            if word != self.state.get("favor"):
                log.info("favor: %s -> %s", self.state.get("favor"), word)
                if word.lower() not in FAVOR_RANKS and word != "N/A":
                    log.warning("unknown favor word %r: add it to FAVOR_RANKS", word)
            self.state["favor"] = word
        return coins

    def devote(self):
        """Devote to the deity in config.json ("deity"), so favor builds up for
        `supplicate corpse`. Switching deities costs 1000 favor, so only once."""
        deity = self.cfg.get("deity")
        if not deity or self.state.get("deity") == deity:
            return
        info = PROMPT_RE.sub("", self.cmd(f"deities {deity}", timeout=6)).strip()
        log.info("deity %s:\n%s", deity, info)
        if self.state.get("deity"):
            # leaving the old deity first: Tecklai's favor fell 2 per kill and per
            # sacrifice once our alignment was far from its own (11-14), and
            # Gangien chose Aer'isalia instead
            t = PROMPT_RE.sub("", self.cmd("devote none")).strip()
            log.info("devote none (leaving %s): %s", self.state["deity"], t[:120])
        t = PROMPT_RE.sub("", self.cmd(f"devote {deity}")).strip()
        log.info("devote %s: %s", deity, t[:100])
        if re.search(r"devote|follow|worship|already", t, re.I) \
                and not re.search(r"no such|not found|must|can't|cannot|syntax", t, re.I):
            self.state["deity"] = deity

    def loot_corpse(self):
        """Empty our corpse here. Only 5 items fit in the inventory, and `get all
        corpse` stops quietly at the fifth: at 21:43 on 11-17 it took coins, two
        bracelets, leggings, boots and a cloak, wore them and walked off, leaving
        the war spear, bag of holding, cuirass, visor, rings and the rest. So get,
        wear, and get again until the corpse gives nothing more."""
        got = False
        for _ in range(12):
            g = self.cmd("get all corpse")
            if "You get" not in g:
                break
            got = True
            self.cmd("wear all")
            items, (n, cap) = self.inventory()
            if n >= cap:
                self.stow()     # scrolls into the bag, if it came out already
                items, (n, cap) = self.inventory()
                if n >= cap:
                    log.info("corpse: inventory full (%d/%d) with %s", n, cap, ", ".join(items))
                    break
        if got:
            self.state["corpse_room"] = None
            left = PROMPT_RE.sub("", self.cmd("look in corpse")).strip()
            log.info("corpse looted; left in it: %s", left.replace("\n", " / ")[:150])
            self.manage_inventory()
        return got

    def supplicate_corpse(self):
        """Ask our deity to bring the corpse here (costs favor)."""
        if not self.state.get("deity"):
            return False
        t = PROMPT_RE.sub("", self.cmd("supplicate corpse", timeout=6)).strip()
        log.info("supplicate corpse: %s", t[:100])
        self.note_favor(t)
        return self.loot_corpse()

    def favor_rank(self, word=None):
        word = (word or self.state.get("favor") or "").lower()
        return FAVOR_RANKS.index(word) if word in FAVOR_RANKS else None

    def note_favor(self, reply):
        """A supplication our favor couldn't pay for: remember that level as
        too low (state.json -> favor_short)."""
        if "inadequate" not in reply.lower():
            return
        self.coins()    # refresh the favor word
        rank = self.favor_rank()
        short = self.state.get("favor_short")
        if rank is not None and (not short or rank > self.favor_rank(short)):
            self.state["favor_short"] = self.state["favor"].lower()
            log.info("favor %s isn't enough to supplicate", self.state["favor_short"])

    def need_favor(self):
        """Favor no higher than a level a supplication was refused at (by default
        "tolerated", where recall was refused): build it up before exploring."""
        if not self.state.get("deity"):
            return False
        if time.time() - self.state.get("race_trouble", 0) < 900:
            # favor drains every tick while the race is troubled: sacrifices
            # can't keep up (ignored -> shunned on 0-xp kills), and each of
            # those fights risked a 45k flee (robber flies, twice in an hour)
            return False
        if self.favor_low():
            return True
        rank = self.favor_rank()
        short = self.favor_rank(self.state.get("favor_short") or "tolerated")
        return rank is not None and short is not None and rank <= short

    def favor_low(self):
        """Favor below config favor_target (default "liked"). Keeping favor in a
        good range always comes first (Gangien, 11-14): it gates supplicate
        recall and corpse, and every flee costs some."""
        if not self.state.get("deity"):
            return False
        rank = self.favor_rank()
        target = self.favor_rank(self.cfg.get("favor_target", "liked"))
        floor = self.favor_rank(self.cfg.get("favor_floor", "tolerated"))
        if rank is None or target is None or floor is None:
            return False
        # hysteresis: farm up to favor_target, then hunt freely until favor falls
        # below favor_floor. Without it favor bounced tolerated <-> liked and the
        # sewer hunting paused at every dip (11-15, no xp for an hour)
        if rank >= target:
            self.state["favor_farming"] = False
        elif rank < floor:
            self.state["favor_farming"] = True
        return bool(self.state.get("favor_farming"))

    def farm_favor(self):
        """Kill easy mobs and sacrifice their corpses until favor is back up.
        Mobs in areas that give no xp still count: sacrifices pay favor anyway."""
        def has_prey(rid):
            r = self.map.rooms[rid]
            # pick_target won't start a fight beside a strong bystander:
            # without this it walked between two giant-ant rooms 150 times
            return rid != self.room and not r["safe"] \
                and not self.peaceful(r.get("area")) and not self.strong_bystander(rid) \
                and any(self.prey_ok(line) for line in r["things"])
        def pays(line):
            st = self.state["mob_stats"].get(line, {})
            return not self.pays_nothing(line) and self.prey_ok(line)

        # mobs that still give experience first, however far: an hour of
        # sacrificing 0-xp ankhegs and ants beside the keep earned nothing
        path = self.map.path_to(self.room, lambda rid: has_prey(rid) and not self.worn_out(rid)
                                and any(pays(l) for l in self.map.rooms[rid]["things"]),
                                self.level)
        if not path:
            # 0-xp prey only nearby; further off, exploring is worth more. With no
            # unexplored exit in reach, though, any distance: on 11-17 favor sat at
            # tolerated for 1.5 hours while it rested in the sewers 48 times
            path = self.map.path_to(self.room, has_prey, self.level)
            if path and len(path) > 15 and self.map.path_to(
                    self.room, lambda rid: bool(self.map.frontier(rid, self.level)),
                    self.level) is not None:
                return False
        if not path:
            return False
        self.set_goal("is earning " + (self.state.get("deity") or "its deity") + "'s favor")
        log.info("favor is %s: hunting %d steps away to sacrifice corpses",
                 self.state.get("favor"), len(path))
        self.walk(path)
        return True

    def hallucinating(self):
        # from about 40 either way score's mental state makes up the objects in
        # rooms and the inventory (it tried eating "(Red Aura) the corpse of Minex")
        return time.time() < getattr(self, "halluc_until", 0) \
            or abs(getattr(self, "mental", 0)) >= 40

    def desperate(self):
        """Starving or dying of thirst with nothing known to eat or drink.
        Not while blind: the food is only unreachable until we can see again.
        Blind and STARVING at #18040 on 11-30, the scroll couldn't be read and
        it prayed (loved -> cherished) with food 32 steps away."""
        if time.time() < getattr(self, "blind_until", 0):
            return False
        return (self.parched and not self.water_known()) or (
            self.starving and not self.food_known())

    def recall_ready(self):
        return bool(self.state.get("deity")) and time.time() - getattr(self, "last_recall", 0) >= 600

    def supplicate_recall(self, why):
        """Beg our deity to send us to our recall point (Hilorex: fountain and
        food). Costs favor, so at most once every 10 minutes."""
        if not self.recall_ready():
            return False
        # already at the recall point: the prayer only moves us to where we stand
        # and costs ~450 favor (a quarter of "respected"). On 11-17 a scroll of
        # return reached #1730, the next tick still felt desperate, and it prayed
        # anyway: liked -> tolerated for nothing
        if self.room and self.room == self.state.get("recall_room"):
            log.info("supplicate recall (%s) skipped: already at the recall point #%s",
                     why, self.room)
            return False
        # or a short walk from it: at 12:14 on 11-18 it prayed in Hilorex's room
        # (#1716), broke and hungry, to be moved next door (liked -> tolerated)
        rec = self.state.get("recall_room")
        near = self.map.path_to(self.room, lambda rid: rid == rec, self.level) \
            if self.room and rec else None
        if near is not None and len(near) <= 8:
            log.info("supplicate recall (%s) skipped: the recall point is %d steps away",
                     why, len(near))
            return False
        self.last_recall = time.time()
        self.set_goal("is praying to " + (self.state.get("deity") or "its deity") + " for rescue")
        before = self.room
        t = PROMPT_RE.sub("", self.cmd("supplicate recall", timeout=6)).strip()
        log.info("supplicate recall (%s): %s", why, t[:100])
        self.note_favor(t)
        self.room = None
        self.localize()
        if self.room is not None and self.room != before:
            self.recalled_at = time.time()
            return True
        return False

    def try_voyage(self, dest=None, want=None, keep=None):
        """Explored everything reachable: pay a known ferryman to sail somewhere
        new, once we're strong enough for it (config voyage_min_level). With
        dest, sail there (if we can't walk there) whatever it holds. With want
        (a room test), only where a walk from the landing reaches such a room."""
        min_level = self.cfg.get("voyage_min_level", 10)
        # no voyages during a mainland stay: the fence hides the walk home, so the
        # isle looked unwalkable and worth a 50 cp fare
        if self.map.fence is not None:
            return False
        # sail wherever we can't walk to: a recall off the ship or out of
        # Blackmoor leaves us back on the isle. Destinations match areas by
        # their words ("Myrlith Isle" is the area "Isle of Myrlith")
        def rooms_of(dest):
            words = set(re.findall(r"[a-z]+", dest.lower())) - {"of", "the"}
            return {rid for rid, r in self.map.rooms.items()
                    if words <= set(re.findall(r"[a-z]+", (r.get("area") or "").lower()))}

        def leads_to(dest):
            there = sorted(rooms_of(dest))
            return bool(there) and any(self.map.path_to(rid, want, self.level) is not None
                                       for rid in there[:3])

        def walkable(dest):
            there = rooms_of(dest)
            return bool(there) and self.map.path_to(
                self.room, lambda rid: rid in there, self.level) is not None

        def worth(dest):
            # an unknown place is worth a look; a known one only while it still
            # has unexplored exits or hunting we may do, and isn't avoided.
            # Sailing to a mapped-out Blackmoor and recalling back cost a
            # dozen fares an hour
            there = rooms_of(dest)
            if not there:
                return True
            open_ = [rid for rid in there
                     if self.map.rooms[rid].get("avoid_until", 0) < max(self.level, 1)
                     and self.map.rooms[rid]["danger_level"] < self.level]
            if any(self.map.frontier(rid, self.level) for rid in open_):
                return True
            # unexplored exits a walk beyond the town count too: the Southern
            # Plains past Blackmoor held 45 while the town itself was mapped out
            if open_ and self.map.path_to(
                    open_[0], lambda rid: rid not in there
                    and bool(self.map.frontier(rid, self.level)), self.level) is not None:
                return True
            hunt = self.cfg.get("hunt_areas", [])
            if any(any(h in (self.map.rooms[rid].get("area") or "") for h in hunt)
                   for rid in open_):
                return True
            # the sewers hunted dry: rooms within a walk of the landing not seen
            # for 3 hours may hold respawns. High Magus Tower's kitchen (servants,
            # a cook: 11-13k each) and a merchant (48k) paid on 11-21 while the
            # mapped-out isle and sewers paid ~11k in 40 hours. At most one such
            # voyage every 2 hours, so a recall home can't turn it into a ferry
            # off (DRY_VOYAGE False): Blackmoor joins the isle on foot (#16835
            # west -> #1716), so on landing the grind walked straight home to
            # the isle's 0-xp orc thieves; two voyages (11-23 22:42, 11-24
            # 00:42) paid 100 cp for nothing
            if DRY_VOYAGE and self.state.get("brave_dry_until", 0) > time.time() and open_ \
                    and time.time() - self.state.get("dry_voyage_at", 0) > 7200:
                stale, reached = set(), set()
                def collect(rid):
                    reached.add(rid)
                    r = self.map.rooms[rid]
                    if not r["safe"] and r["danger_level"] < self.level and not self.worn_out(rid) \
                            and not self.peaceful(r.get("area")) \
                            and time.time() - r.get("seen_at", 0) > 3 * 3600:
                        stale.add(rid)
                    return False
                # from every part of the destination: Blackmoor's first room
                # (#16800) is a dead end on its own
                for rid in open_:
                    if rid not in reached:
                        self.map.path_to(rid, collect, self.level)
                if len(stale) >= 20:
                    return True
            return False
        fares = [(d, f) for d, f in self.state.get("fares", {}).items()
                 if time.time() - f.get("taken_at", 0) > 600
                 and f.get("room") in self.map.rooms and f.get("npc")
                 and not walkable(d) and (d == dest if dest else
                                          leads_to(d) if want else worth(d))]
        if not fares or self.level < min_level:
            return False
        dest, fare = fares[0]
        # keep a little for food: 100 cp, or 20 while lowering alignment, when it
        # may not grind for coins (align_safe) and Hilorex feeds it for 1 cp
        if keep is None:
            # a 100 cp reserve kept it home with 143 cp for an hour on 11-13, every
            # mob on the isle paying 0 xp and Mistwood's paying ones across the water
            keep = 20 if self.align_hunting() else self.cfg.get("voyage_reserve", 40)
        if self.state.get("copper", 0) < fare["copper"] + keep:
            # bank and purse together can't cover it: don't walk to the bank. Each
            # grind step did on 11-11, 15 bank trips in 30 minutes and no kills
            if self.state.get("copper", 0) + self.state.get("bank_cp", 0) < fare["copper"] + keep:
                return False
            if not self.withdraw(fare["copper"] + keep - self.state.get("copper", 0)) \
                    or self.state.get("copper", 0) < fare["copper"]:
                return False
        # the fare tell arrives before the prompt moves us, so its recorded room
        # can be the one we came from: use a room the ferryman was seen standing in
        seen = [rid for rid, r in self.map.rooms.items()
                if any(t.lower().startswith(fare["npc"]) and " tells you" not in t
                       for t in r["things"])]
        if seen and fare["room"] not in seen:
            fare["room"] = seen[0]
        if self.state.get("brave_dry_until", 0) > time.time():
            self.state["dry_voyage_at"] = time.time()
        self.set_goal(f"is setting sail for {dest}")
        if not self.goto(lambda rid: rid == fare["room"], why=f"ship to {dest}") \
                or self.room != fare["room"]:
            log.info("voyage to %s: didn't reach the dock #%s (in #%s)", dest, fare["room"], self.room)
            return False
        coins = self.coins()
        amount, unit = fare["price"].split()
        unit = {"copper": "cp", "silver": "sp", "electrum": "ep", "gold": "gp",
                "platinum": "pp"}.get(unit, unit)
        # pay in the quoted coin if we have it, otherwise the copper equivalent
        if coins.get(unit, 0) >= int(amount):
            pay = f"give {amount} {unit} {fare['npc']}"
        elif coins.get("cp", 0) >= fare["copper"]:
            pay = f"give {fare['copper']} cp {fare['npc']}"
        else:
            log.info("can't pay %s in coins we hold: %s", fare["price"], coins)
            return False
        t = self.cmd(pay, timeout=8)
        # "In just a second..." (13:01 on 11-17): the ship isn't in yet and no
        # coins change hands. Walking off then lost the trip: wait at the
        # gangway and offer again
        for _ in range(9):
            if "You give" in t or "just a second" not in t:
                break
            self.read(timeout=10)
            t = self.cmd(pay, timeout=8)
        log.info("VOYAGE to %s: %s -> %s", dest, pay, PROMPT_RE.sub("", t).strip()[:120])
        if "You give" in t:
            fare["taken"] = True
            fare["taken_at"] = time.time()
            self.save()
            # ride it out: on 11-12 it paid, then walked off hunting before the
            # ship sailed and lost the fare. Wait for "We have docked"
            # the ship docks only once a passenger stirs: "The brow sentry wakes
            # you", ~10 s after the first command following the wait. Waits of
            # 120 / 300 / 600 s docked at 2:10 / 5:10 / 10:15 (11-18, 11-19).
            # Wait the ~2 minute crossing, then look about until it docks
            end = time.time() + 130
            docked = False
            while time.time() < end and not docked:
                docked = bool(re.search(r"we have docked|ride is finished",
                                        self.read(timeout=5) or "", re.I))
            end = time.time() + 120
            while not docked and time.time() < end:
                t = self.cmd("look", timeout=8) or ""
                t += self.read(timeout=10) or ""
                docked = bool(re.search(r"we have docked|ride is finished|wakes you", t, re.I))
            # ashore: place ourselves before the caller looks for its shop. With
            # self.room None the gear trip found no path to the armourer, gave
            # up, and walked home; three fares (05:05-06:28 on 11-19), no gear
            time.sleep(2)
            self.room = None
            self.localize()
            return True
        return False

    def try_gates(self):
        """Try opening gates/portcullises/trapdoors mentioned in room descriptions,
        once per room, in case one leads somewhere new."""
        tried = self.state.setdefault("gates_tried", {})

        def untried(rid):
            return bool(set(self.gate_cmds(rid)) - set(tried.get(rid, [])))
        path = self.map.path_to(self.room, untried, self.level)
        if path is None:
            return False
        if path:
            log.info("heading %d steps to try a gate", len(path))
            if not self.walk(path, stop_for_mobs=False) and not untried(self.room):
                return True
        rid = self.room
        cmds = self.gate_cmds(rid)
        for w in sorted(set(cmds) - set(tried.get(rid, []))):
            tried.setdefault(rid, []).append(w)
            t = PROMPT_RE.sub("", self.cmd(cmds[w], timeout=8)).strip()
            log.info("%s in #%s: %s", cmds[w], rid, t[:80])
            if not cmds[w].startswith("open "):
                self.room = None    # boarding something may carry us off
                self.note_portal(rid, cmds[w])
                self.save()
                return True
            if re.search(r"you open|opens|lowers|raises|creaks", t, re.I):
                self.refresh_exits()
        return True

    def note_portal(self, rid, cmd):
        """After a typed command (e.g. ENTER to board the airship), see where
        we are; if it carried us off, remember it as a way to reach that area."""
        if self.localize() is None or self.room == rid \
                or self.room in self.map.rooms[rid]["exits"].values():
            return
        log.info("PORTAL #%s %r -> #%s (%s)", rid, cmd, self.room,
                 self.map.rooms[self.room].get("area"))
        self.state.setdefault("portals", {}).setdefault(rid, {})[cmd] = self.room

    def take_portal(self):
        """Nothing reachable left: ride a known portal (the airship) back to
        where it leads if unexplored exits are reachable from there at our
        level. At most once every PORTAL_GAP seconds."""
        if time.time() - self.state.get("last_portal", 0) < PORTAL_GAP \
                or self.hp < 0.9 * self.maxhp:
            return False
        portals = self.state.get("portals", {})
        has_frontier = lambda rid: bool(self.map.frontier(rid, self.level))
        def useful(rid):
            return any(dest in self.map.rooms and
                       self.map.path_to(dest, has_frontier, self.level) is not None
                       for dest in portals.get(rid, {}).values())
        path = self.map.path_to(self.room, useful, self.level)
        if path is None:
            return False
        self.state["last_portal"] = time.time()
        if path and (not self.walk(path, stop_for_mobs=False) or not useful(self.room)):
            return True
        rid = self.room
        for cmd, dest in portals[rid].items():
            t = PROMPT_RE.sub("", self.cmd(cmd, timeout=8)).strip()
            log.info("taking portal %r in #%s toward #%s: %s", cmd, rid, dest, t[:80])
            self.room = None
            self.note_portal(rid, cmd)
            break
        self.save()
        return True

    def gate_cmds(self, rid):
        """Commands a room suggests trying, keyed as saved in gates_tried:
        `open` for gates in its description, and "Type ENTER to ..." hints."""
        r = self.map.rooms[rid]
        cmds = {w.lower(): f"open {w.lower()}" for w in GATE_RE.findall(r["desc"])}
        for text in [r["desc"]] + r["things"]:
            for c in TYPE_RE.findall(text):
                if c.split()[0].lower() not in TYPE_SKIP:
                    cmds[c.lower()] = c.lower()
        return cmds

    def refresh_exits(self):
        """Re-read the current room after something changed its exits."""
        info = self.parse_room(self.cmd("look", expect=r"^Exits:"))
        if not info or self.room not in self.map.rooms:
            return
        r = self.map.rooms[self.room]
        new = [d for d in info["exits"] if d not in r["exits"]]
        for d in new:
            r["exits"][d] = None
        if new:
            log.info("new exits in #%s: %s", self.room, new)
        r["sig"] = info["sig"]

    def status_line(self):
        fr = sum(1 for rid in self.map.rooms if self.map.frontier(rid, self.level))
        return (f"L{self.level} hp {self.hp}/{self.maxhp} mv {self.mv}/{self.maxmv} "
                f"rooms {len(self.map.rooms)} frontier {fr} kills {self.state['kills']} "
                f"deaths {self.state['deaths']} room #{self.room}")

    def run(self):
        backoff = 5
        self.rebuild_killtrack()
        while True:
            try:
                self.connect()
                backoff = 5
                last_status = 0
                while True:
                    try:
                        self.step()
                    except Died:
                        self.on_death()
                    except Disconnected:
                        raise
                    except OSError as e:
                        if e.errno != errno.ENOSPC or isinstance(e, ConnectionError):
                            raise
                        # disk full while writing (map, state, a log): not the
                        # link. Carry on like any bad tick, without logging out
                        log.warning("disk full in a step; carrying on")
                        time.sleep(2)
                    except Exception:
                        # one bad tick (e.g. lost track of the room at -10 hp)
                        # mustn't end the bot: log it, re-place ourselves, go on
                        log.exception("step failed; carrying on")
                        self.room = None
                        time.sleep(5)
                    # a stop asked for mid-fight waits for the fight to end: quitting
                    # with a mob on us cost 235k xp at L19 (link-dead in combat)
                    if self.stop_asked and (not self.fighting
                                            or time.time() - self.stop_asked > 150):
                        raise KeyboardInterrupt
                    if time.time() - last_status > 120:
                        log.info("STATUS %s", self.status_line())
                        last_status = time.time()
            except Disconnected as e:
                log.warning("disconnected: %s; retry in %ds", e, backoff)
            except (socket.timeout, ConnectionError, OSError) as e:
                log.warning("connection error: %s; retry in %ds", e, backoff)
            finally:
                try:
                    self.save()
                except Exception:
                    log.exception("save failed")
                if self.conn:
                    self.conn.close()
            time.sleep(backoff)
            backoff = min(300, backoff * 2)


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.handlers.RotatingFileHandler(
                      os.path.join(HERE, "logs", "bot.log"), maxBytes=BOT_LOG_MAX, backupCount=1),
                  logging.StreamHandler(sys.stdout)])
    with open(CONFIG) as f:
        cfg = json.load(f)
    bot = Bot(cfg)
    # background processes ignore SIGINT: let `kill` (SIGTERM) save and stop too
    def on_term(*_):
        if bot.fighting:
            if not bot.stop_asked:
                log.info("stop asked mid-fight; stopping when it ends")
                bot.stop_asked = time.time()
            return
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)
    try:
        bot.run()
    except KeyboardInterrupt:
        log.info("stopping; saving")
        bot.save()
        if bot.conn:
            bot.conn.send("save")
            bot.conn.send("quit")


if __name__ == "__main__":
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    main()
