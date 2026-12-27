# Cartobot: Dawn of Demise explorer bot

An autonomous bot that logs in to Dawn of Demise (`tdod.org:4000`) as **Cartobot**
(a Half-Troll Warrior), maps every room it can reach, and levels up.

## Run

```sh
python3 dodbot.py          # runs until Ctrl-C; echoes all MUD traffic to stdout
python3 dodbot.py --quiet  # same, but only the bot's decision log
python3 render_map.py      # writes html/ (player, areas, vnums, mobs pages) and html/maps/
```

Only the Python 3 standard library is needed. Credentials are in `config.json`, which is mode 600.

`kill` (SIGTERM) saves and quits. If it arrives mid-fight, the bot finishes the fight
first (at most 150 s). Quitting with a mob still on it once cost 235k xp at L19.

## What it does each tick

1. **Survive.** It flees below 40% HP, or sooner, once its hp is no more than 2.5× the worst
   single-round loss of the fight (an ogre group hit for 42 a round and killed it from 73 hp).
   A round is measured prompt to prompt (`round_worst`). The fight loop's own reads could
   span two rounds, which doubled it, and at L23 a flee costs 45k xp (a wild tabby, 11-09).
   Every failed flee costs xp. So once a flee has failed, it stops fleeing a foe whose condition
   is "covered in blood" or worse, and fights on. At L21 an orc captain blinded it, 12 flee attempts
   in a row failed (about 150k xp), and it died anyway.
   It quaffs potions below 45% (or 3× the worst round), and sleeps to heal in a
   calm room at least 3 steps from known danger. Below 25% hp it sleeps where it is
   first, even when thirsty or hungry: a climb out of a pit, or a walk, can kill it.
   But if it fled or was attacked in the last 2 minutes, something may be following it, so
   below 25% hp it first tries `supplicate recall` to get out.
   It doesn't do this when attacked in the last 2 minutes or next to known danger; then it retreats. It wakes if attacked while asleep,
   drinks at fountains (in batches until `score` stops reporting thirst),
   eats whatever it carries (learning which items are edible), eats body-part
   scraps, and buys food from Hilorex for 1 copper (he conjures it onto the floor). It
   also buys food (2 of the cheapest it can afford) from any known shop selling it
   (`SHOP_FOOD`): the Arravale fruit stall, the Blackmoor bakery, butcher, grocers and
   so on. Before that it starved for an hour in Arravale, a voyage from Hilorex. A shop
   that answers "You can't do that here." (its keeper is away) is skipped for an hour.
   It checks `score` every 5 minutes for hunger and thirst. When starving with no
   food known, it explores instead of resting. "You are DYING of THIRST!" and "You are
   STARVING!" wake a sleeper, so then it gets up and goes for water or food (or explores
   for some) once it has at least half its HP: hunger only drains a little HP, but
   exploring hurt gets it killed. DoD's own wording ("You are really hungry.", "You are
   starving to death.") is matched too (`HUNGRY_RE`, `STARVING_RE`, `THIRSTY_RE`); the
   old exact tests missed it, and it starved into hallucinations on 11-09.
   If it's starving or dying of thirst and knows no food or water, it first tries
   `supplicate recall` (Tecklai, costs favor) to get back to Hilorex's fountain and food,
   at most once every 10 minutes. When HP is low it sleeps in a healer room if one is
   within 40 steps: rooms with Hilorex, or a healer, priest or cleric, plus any room where
   a heal landed on it; failing that, the Magical Room or another no-fight room.
   When only movement is low, it rests where it is. "You are too exhausted." means no movement
   is left, so it sleeps on the spot until movement recovers instead of trying to walk.
2. **Fight.** For each mob it keeps a **kill level**: an estimate of the level at which
   it kills that mob easily (`kill_level()` in `dodbot.py`). It attacks when its own
   level is at least that, or at least one more when below 80% hp.
   - `consider` gives a rating relative to the level it asked at. Experience and strength
     phrases are scored and summed: "not nearly as experienced" −3, "about as
     experienced" 0, "far more experienced" +3, "extremely experienced" +5. The strength
     part of "would require a bit of luck to take down" scores +2, and "a lot of luck and
     equipment" scores +4. Unrecognised
     wording counts as dangerous, and a reply with no rating in it (a mob walking off) is
     ignored. A rating of 1 or less is an easy fight at that level, and each point more
     needs another level. So kill level = level asked at + rating − 1.
   - Every 3 wins take a level off, up to 2.
   - A flee or death raises the kill level above the level it happened at: +1 per flee,
     +2 per death. A mob it has never beaten that isn't rated weaker (rating 0 or more) needs one
     more level: the estimate is optimistic at the edge. A flee is excused when the bot has beaten that mob twice for each
     bad fight. It was 5 times until a mischievous rat worth 20–40k xp a kill was locked out
     by one flee (about 22k) after 4 wins. A death always counts, and it counts against the mob the bot was
     fighting, even if it died somewhere it couldn't place.
   - The estimate stays valid as the bot levels up. A mob not yet beatable that was only
     rated at a lower level, or never properly rated, gets `consider`ed again (at most
     once an hour) for a sharper estimate, and any mob is re-`consider`ed when met at a new level.
   - The giant snake is marked `never` in `mob_stats`: its 30 wins paid less than its
     flees and death cost.
   - It doesn't start a fight in a room holding a much tougher mob: one with a kill level
     3 or more above the bot's, or one rated as dangerous at a lower level. Grinding
     doesn't count such rooms as prey either. At L16 in the lower sewers, two skeletons
     "extremely experienced" sitting next to a mischievous rat joined in and took the bot
     from 207 to 27 hp in one round, and it died. That death was taken off the rat.
     It also stays out of rooms holding 5 or more mobs. At L18, 4 goblin warriors and Ned
     Shankshaft joined a fight with a giant ant in #5139 and took it from 229 to 0 hp.
     Favor hunting skips those rooms too: otherwise it walked between two giant-ant
     rooms 150 times, never allowed to attack.
   - `html/mobs.html` lists every mob's kill level; green ones it hunts now.
   - `html/items.html` lists every item the bot knows of and where to get it: sold in a
     shop (price and level, from `state.json` → `shops`), dropped by a mob (autoloot's
     "You get X from the corpse of Y", in `state.json` → `loot` with the rooms and a
     count), or lying in a room (non-mob room lines such as "A rusty sword lies here.",
     in `state.json` → `floor_items`).
   - Every item it carries or wears is identified once by reciting a scroll of identify
     (`recite identify <item>`; never the bare keyword "scroll", which could read a
     scroll of return). What the scroll says is kept in `state.json` → `item_ids`, keyed
     by the item's name: type, wear location, level, weight, value, average damage, armor
     and affects, plus the raw text. Each one is logged as `IDENTIFY`. When the scroll names a
     different object (the keyword "defense" picked a bracelet, not the medallion), that is
     filed under the object's own name and the next keyword is tried. New items are
     identified before `compare`; worn ones one per 5 minutes. The result can overrule
     `compare`: an item above the bot's level, or one whose hitroll + damroll affects are
     negative, is dropped without being tried on. A weapon is worn when its average damage
     + damroll + hitroll/2 beats the identified wielded weapon's, and dropped when it doesn't.
     What is wielded is read from `equipment` before each sort, not remembered. Poison
     that saps strength ("You are too weak to wield ...") unwields the weapon. At L22 a
     stale record once made the bot drop and sacrifice its own massive longsword as "no
     better than itself". While bare-handed, any weapon counts as better and none is dropped.
     If an identified weapon that a known mob drops (`loot`) would score at least a third
     higher than the wielded one, hunting that mob comes before the usual hunting
     grounds (`weapon_wanted`, logged "grinding: hunting X for Y"). When no such mob is in sight, it walks to the rooms where it
     was killed before, each at most every 20 minutes, since wanderers move. After the L22 loss it
     First, though, it fetches such a weapon if one was seen lying on a floor it can reach
     (`fetch_floor_weapon`, from `floor_items`). It `get`s the weapon there, and a room
     where the weapon is gone, or that it can't reach, is struck from the record.
     went after the mysterious native on Myrlith (#2255) for its war spear.
     Items on the `unwearable` list are identified too. A weapon that identify scores as
     better comes off the list and is worn, even if it costs a point of hitroll, which
     the weapon score already weighs. Before this, every war axe the goblin chieftan
     (#2794) dropped after the L22 loss was sacrificed unseen, because it had once lost
     out to the war spear.
     The weapon hunt goes down a list, best first, and takes the first weapon whose mob
     is in sight or has a kill room not visited in the last 20 minutes. So when no native
     is about, it goes on to the next. While the wielded weapon scores under 8, the list
     ends with weapons mobs drop that were never identified, most often dropped first.
     Only weapons dropped at least 3 times make that list. That sends it to the goblin
     chieftan for his war axe. A kill room counts as visited only once the bot reaches it,
     or after 3 walks there were cut short (by a fight on the way, say). Identify writes
     affects as "hit roll"/"damage roll". The weapon score and the negative-affects check
     now read those names; before this fix they never counted a weapon's bonuses.
     The bot keeps 3 scrolls (`WANTS`). With none, every 30 minutes (`ID_GAP`) it goes to
     a known seller, sailing there if it must. If no seller is known, it sails to
     Blackmoor, where they're sold, and `list`s each shop there with a named keeper
     ("Brilath, the Sage") until one has them. The Mystic Scribe (#17013) sells them for
     20 cp, along with return (23 cp) and flying (16 cp) scrolls. Brilath's Wondery (#17015)
     sells the bag of holding (70 cp). Before the trip it withdraws, from the nearest
     bank, enough for everything it's missing plus a fare. It buys the bag first, and puts
     scrolls in the bag when a purchase won't fit. After it lands, the trip goes on straight
     away: favor hunting had walked it back out through Blackmoor's warriors' guild,
     where Breaker the Bouncer (#16835 west) throws non-members to Hobgoblin Keep #1716.
     Until it docks (2 minutes after paying the fare) it waits aboard rather than giving
     up: with no path from the ship to the shop, hunting took over, and it walked off the
     dock into Blackmoor's tower clerk (329 → 61 hp) and Crow Marsh without shopping.
   - `inventory` sometimes answers "You are carrying(5/5): Nothing."; the bot asks again. Seen
     that way, the goblin chieftan's war axe was never compared with the gleaming longsword,
     and the next (correct) listing dropped it as "inventory full".
   - **Hold.** With `config.json` → `"hold": true` it stays logged in, eats, drinks and rests
     in a safe room (a no-fight room or the Magical Room), and does nothing else: no hunting,
     patrols, exploring, shopping or voyages. Set on 2026-11-07 at L23, after losing the war
     spear and its armour with a corpse left every hunt a 45k-xp flee (1.5M xp and two deaths
     in five hours). Set it to false (and restart) to resume.
   - **Targets.** `config.json` → `targets` lists mobs the owner wants killed once, each
     `{"mob": keyword, "room": vnum, "via": [vnum, dir]}`. `via` is the door that leads into
     a room behind a locked door. When nothing more urgent is pending (after gear trips) and
     hp is at least 90%, it walks to the door, clears that door's "locked" block and tries it
     (`open`, then `unlock` with whatever key it carries). Once inside, it attacks the mob
     unless its consider rating says it needs more than one level above ours. Each target is
     tried at most once an hour. A win puts its keyword in `state.json` → `targets_done`.
     The first target is Yigos in #1712 (Hobgoblin Keep), which is never mapped: the only
     locked way in found is #1690 east ("You lack the key."), so the bot needs that key first.
   - **Buying armour and weapons.** `config.json` → `gear_buy` lists shop items to buy once
     each (recorded in `gear_bought` in `state.json`), in order: now Blackmoor's fullplate
     set from Crobins First Defense (#16905, about 330 cp in all), a bastard sword (#16907), a steel visor,
     and Mistwood's elven longsword, chainmail, helm of valor and shield (#90824/#90825).
     Each is put on (if `compare` says it's better) before the next is bought, since only
     5 items fit. It withdraws what the list costs (and banking keeps that much back, which it
     didn't at first: the money went into Blackmoor's bank on landing) and sails to Blackmoor when no seller
     can be walked to, waiting aboard until it docks; it tries every 30 minutes. It buys
     by a keyword only that item has in the shop, or else `N.keyword` ("plate gorget" and
     "leather gorget" are both `gorget`). The shop's own order isn't always the list's
     (`2.sleeves` got the leather sleeves, not the plate), so when the reply names another
     item it tries the other `N`s. Added after the L23 death lost the war spear and
     all its armour with the corpse, leaving it at hitroll −5 in the newbie chest's gear.
     "You can't use X yet." means the item's level is above ours (the level column of a shop
     list, kept in `state.json` → `shops`). Items above our level are left off the list, and a
     refusal anyway puts the item in `gear_level` for the next level. Every armour and weapon
     sold in Blackmoor and Mistwood is level 24 or more. At L24 the bastard sword and steel
     visor become usable, at L25 the plate boots and tower shield, at L26 the fullplate
     leggings and at L28 the fullplate armour. 3 failed tries for another reason, or no money,
     marks an item given up in `gear_bought`; empty it to try again.
     The identify stats show on `html/items.html`.
   Prey in the areas listed in
   `config.json` → `hunt_areas` (now Lost Civilization, whose crawlers, shriekers and robber
   flies pay 2–5k xp a kill, and the Isle of Myrlith) is hunted before prey elsewhere.
   When a kill says "You receive 0 experience points.", that mob (`noxp` in its
   `mob_stats`) is skipped from that level on. Other mobs in the same area still pay.
   Marking whole areas worn out shut six areas at level 15, and with nowhere left to
   make the 50 kills that reopen them, it sat idle. Areas in `config.json` → `peaceful_areas` (matched as substrings; now Town of Knat,
   Maidens Voyage and Town of Blackmoor) are never hunted, only walked through and fought in self-defence.
   Killing Knat's townsfolk turns its guards on the bot (4 flees in one visit). On the
   ship, attacking the crew is what nearly killed it twice. A Blackmoor beggar that consider
   rated "slightly more experienced and about as strong" took it from 220 to 3 hp, so the
   town of Blackmoor is only mapped for now, not hunted.
3. **Improve.** After a level-up it walks to the Training Room and spends practices on
   warrior skills (long blades, parry, enhanced damage, kick, ...). It compares loot
   against what it's wearing and wears upgrades. If it loses its gear (fewer than 9 items
   worn, `GEARED`) or has no weapon wielded, it refits from Hilorex's armor chest and Gurg (checked
   every 15 minutes). When a mob DISARMS it, it picks the weapon up and wields it again
   mid-fight. A mischievous rat once left it bare-handed for 5 hours (hitroll 14 → 1).
   The chest in #1731 was gone by 11-07, and regear used to stop when it found no chest,
   so the bot hunted with no gear and no weapon (hitroll −7) after the 10:35 death in #5139.
   Now it asks Gurg for a weapon whether or not a chest is known. The chest's room is saved
   (`state.json` → `chest_room`) and used when the map no longer lists the chest.
   **Rebuild.** When the corpse can't be recovered (the walk back fails, it is in a closed
   area, or it had decayed) `rebuild_gear()` starts at once: it refits from the chest and
   Gurg, starts the armour hunt over in every drop room, and takes anything bought from
   `gear_buy` that it no longer has off `gear_bought` so it is bought again when its level
   allows. Owner targets (Yigos) wait until it is geared again (9 items and a weapon):
   Yigos killed it in its regear kit on 11-08.
   **Grinding the kit back.** `equipment` also gives the empty slots (`SLOTS`, by
   identify's wear location). While any slot is empty and the loot table knows a mob it
   has beaten (3+ wins, no deaths, few flees) that dropped armour for that slot, the
   armour hunt goes on even with 9+ items worn: e.g. hobgoblin sergeants for the wooden
   buckler (shield) and dirty brown tunic (about body). Each drop room is visited at most
   every 20 minutes, and the log shows the empty slots ("armour hunt: ... (empty: ...)").
   Mobs that drop the gear being ground for (`gear_mob`: the armour hunt's and the weapon
   hunt's mobs) count as prey even when they pay no experience. On 11-10 it walked past a
   mysterious native it was hunting for a war spear because natives pay nothing at L23.
   An item identify places in an empty slot (by its wear location; lights count for `light`)
   is worn without asking `compare`. With no ring on, `compare ring` compared two carried
   orc's rings ("look about the same"), so it sacrificed every one while its finger was bare.
   **Light.** `light` is a slot too (`<used as light>`). While it's empty, `light_trip` buys
   the cheapest torch or lantern (`LIGHT_ITEM`) from a known shop within 40 steps and wears it.
   They cost 1–3 cp at Blackmoor's #16946, Aaralae's #14116 and Mistwood's #90830. None is on the
   home isle, so with no shop on foot it sails to one (`try_voyage(want=...)`) when it has the fare + 30 cp.
   The eye of Hilorex fell to scraps in a fight on 11-12, its torch burned out, and seven Northwoods
   rooms mapped as "(dark room)" on 11-13. After sailing, the 15-minute wait between light trips is cleared so it
   buys on landing: the first light voyage (04:44) landed and walked straight home on an armour hunt.
   It buys a lantern or lamp before a torch: torches burned out in about 20 minutes (silently, during sleep), and the bot sailed four times in an hour on 11-13 to replace them. Lanterns lasted about 30 minutes. So it now buys spares (config `light_spares`, default 4, set to 8 on 11-13 so a voyage lasts about four hours of light, while it has the price + 5 cp) and keeps them in the bag of holding. When the light slot empties it holds one from the bag (`fetch`) before thinking of a voyage. In the dark `look in bag` says only "It is pitch black", so it also tries `get lantern bag` (then lamp, torch, candle) blind: on 11-13 it sailed for a lantern with four in the bag. Out of light, with no spare and less than fare + 35 cp (`light_coins`), it kills beaten-often mobs for their coins even when they pay no experience. With 64 cp and its lantern burnt out it patrolled for an hour on 11-13 (4 kills). Coins take an inventory slot: with all 5 full, "coins: you can't carry that many items" lost the coins of 67 kills by 11-13. Now a failed pickup bags a spare light, or a second food item (eating looks only in the inventory), and tries again. Without one it saw nothing in dark rooms at night ("It is pitch black").
   **Armour hunt.** While fewer than 9 items are worn, the grind hunts mobs that have dropped
   armour (`state.json` → `loot`, typed armour by identify or by name) and that it has beaten
   at least 3 times with no deaths and at most one flee per 5 wins, even mobs that pay no
   experience. Examples are orc sergeants (ring mail), the warleader (scale), hobgoblin
   sergeants (buckler, tunic), the goblin chieftan (wolf's skull) and Gorstal (iron helmet).
   It wears what `compare` likes. Each drop room is revisited at most every 20 minutes.
   Gorstal has also dropped a black key, which may open #1690 east (Yigos); keys are kept.
   Getting and wearing chest items is retried up to 4 times (`retry_fumble`, `FUMBLE_RE`) on
   the game's fumbles: "You go to reach for it, but pick your nose instead.", "...but it's
   under a pile of other stuff...", "It's just beyond your grasp..." and "In just a second...".
   They have come up 235 times since 11-06, and on 11-07 they cost it the basinet, cloak and
   boots. Scrolls are stowed in the bag first so the 5 inventory slots have room.
   It also wakes and stands to retry when it gets "In your dreams, or what?". At favor shunned
   it was put to sleep in the middle of a regear with no `sleep` sent ("You collapse into a
   deep sleep.").
4. **Explore.** It walks to the nearest unexplored exit and opens closed doors. It
   records blocked or locked exits and retries them 5 levels later. A move gets blocked for
   silence only if a `look` after it is still answered: when the server itself went quiet,
   four unanswered moves blocked #2202 northeast, the only way off the Myrlith pier. If fewer
   than 100 rooms are reachable and one of them has a blocked exit back to a room outside them,
   it walks there and retries that exit (at most every 30 minutes).
   It never routes into a room whose every exit is a known wall ("Exits: none", e.g. the
   stonework cave #16369 in Apshai, which searching can't open). If it ends up in one
   anyway, it `supplicate recall`s out instead of idling there.
5. **Voyage.** Once nothing reachable is left to explore and it's at least
   `voyage_min_level` (config, default 10), it pays a ferryman whose fare it has heard,
   e.g. `give 50 cp drarec` for the ship to Blackmoor. Coin values:
   1 gp = 100 cp = 10 sp = 2 ep, 1 pp = 5 gp.
   It pays in the room where it saw the ferryman standing (Drarec is at the end of the
   pier, #2282). The fare tell can arrive before its position updates, so the room
   saved with the fare may be the one it walked in from.
   The ship is an area of its own ("Maidens Voyage - Part 1") with its own crew to get
   through. It's in `peaceful_areas`: the bot explores it but leaves the crew alone, and
   `voyage_min_level` is 16. It sails wherever it can't walk to, at most once every 10
   minutes per fare. A recall out of Blackmoor leaves it on the isle, so it takes Drarec's
   ship back. In Blackmoor, Umeaf's ship ("Passage to Myrlith Isle costs 1 electrum
   piece.") returns. Destinations match areas by their words ("Myrlith Isle" is "Isle of
   Myrlith"). The trip takes about a minute ("Your ride is finished. We have docked.").
   It only sails somewhere it hasn't mapped yet, or somewhere that still has unexplored
   exits (in its own rooms or anywhere it can walk to from there, like the Southern
   Plains past Blackmoor), or a `hunt_areas` area it may enter. Once Blackmoor was mapped out, it sailed
   there, found nothing to do, recalled, and sailed again: a dozen fares an hour.
6. **Grind.** When nothing reachable is left to explore, it revisits rooms with
   beatable mobs. If there are none, it walks back to mobs not yet beatable whose kill
   level was estimated at a lower level, so it can `consider` them again (each mob at most once an hour). It makes one such trip
   an hour even when easier prey is about, since tougher mobs pay more. After that it tries
   what rooms suggest: `open` for gates in descriptions, and "Type ENTER to …" hints (help
   text and risky commands such as `quit` are skipped; see `TYPE_SKIP`). Each suggestion
   is tried once per room. If a typed command carries it somewhere else (ENTER at Erian's
   clearing boards the airship to Scotia), that's saved in `state.json` → `portals`, and
   with nothing else to explore it rides it again (at most every 2 hours, `PORTAL_GAP`, at
   90%+ hp) when unexplored exits are reachable from where it lands.
   Two worn items that keep replacing each other (e.g. a torch and another light the
   game can't `compare`) are settled by dropping the one taken off. When an item won't go on because its slot is taken, the bot removes the item `compare` called worse, then tries again. If the new item still won't fit, it puts the old one back. `compare` only weighs armour, so `worth` is checked before and after each change. Any change that costs any hitroll is undone (small losses added up) and the item marked unwearable. An ankheg's exoskeleton had taken hitroll from 14 to 2 at L17. `state.json` → `remove_once` holds keywords of worn items to take off and drop on the next tick. When hungry, it no longer tastes weapons, `(Magical)` items or coins: "the mundane sword" shattered into shards that cut it. An item that still can't be worn ("It won't fit overtop of what you're already wearing.") is recorded in `state.json` → `unwearable` and dropped. A spiked warg collar that `compare` rated against a belt was otherwise retried 59 times in an hour. With nothing else to do, it patrols: it walks to the nearest room it
   hasn't seen for 30 minutes (`PATROL_GAP`), fighting what it meets, since respawned mobs
   only show up when it looks. Stale rooms in `hunt_areas` come first, area by area in the order listed, however far: patrolling only
   the nearest kept it among Arravale's newbie students (0–260 xp) for an hour while the
   Lost Civilization's crawlers and shriekers (1,300–2,500 xp) were 59 steps away.
7. **Shop.** The first time it's in a room with anyone there, it tries `list`; shops and
   their prices go in `state.json` → `shops`. It keeps a bag of holding, 2 scrolls of
   return/recall and 1 scroll of flying (`WANTS` in `dodbot.py`), buying them when it
   passes a shop that sells them, or making a trip every 30 minutes if a known shop has
   something it can afford (keeping 100 cp back). Scrolls are kept in the bag, since only
   5 items fit in the inventory. When a full inventory leaves a kill's coins on the corpse
   ("coins: you can't carry that many items", 68 times by L20), it bags the scrolls and
   takes the coins before sacrificing the corpse. A return scroll is its first way out when sealed in or
   desperate for food or water (before `supplicate recall`), and a flying scroll gets it out
   of pits without searching for the hidden one.
   When the inventory is full (and before eating), it drops what it can live without,
   keys last, but never food, potions, scrolls or the bag. A worn item swapped for an
   identical one counts as a spare and is dropped.
8. **Search.** Only with a reason, or while waiting anyway, never more than one room per
   10 minutes (`SEARCH_GAP`) or 3 times per room (`SEARCH_PASSES`; `state.json` →
   `searched`):
   - While resting for mobs to respawn, it searches the room it's in, only directions the
     room's text mentions ("a wind current ... from the east"). It doesn't walk anywhere
     to search.
   - When sealed in (no route back to a trainer), it walks to the least-searched reachable
     room and tries every exitless direction.
   - A door a search reveals is remembered (`state.json` → `hidden_doors`). It hides again
     on area reset, so "cannot go that way" there means search it out and `open` it, not a
     wall. A revealed door isn't in `exits` either, so the bot opens it and goes at once.

After a death, the room is marked dangerous until the bot has gained two levels, and two
more for each earlier death there (`deaths` on the room): #249's shadow guardian killed it
at L23 as soon as the L20 quarantine ran out. It won't
hunt or patrol through them, or wander into them at random when the map looks stuck: aggressive mobs there attack it in passing, and every flee
costs ~14,000 xp, more than a dozen kills earn. When
nothing else is reachable, it will walk through rooms quarantined at lower levels to reach
unexplored exits, but not within an hour of its last death or 15 minutes of a flee, only with at least 90% hp, and at most
once every 3 hours. At L18 it braved twice in half an hour: once it fled the orc sergeant, and once it died in the burrows' Pack room and lost its corpse. Braving passes only rooms rated up to its own level: allowed two above, at L23 it braved
Tunnels under Orborlon (rated 24) and a cave fisher killed it, losing the corpse with the war
spear. The death room is read from the last prompt before the death text, since a mob that
chases it after a flee kills it before it has looked (that death was logged as #None).
A room it fled from an attacker in (one it didn't choose to fight) is quarantined at
level + 1 (`FLEE_SLACK`), so braving doesn't lead it back to the same attacker straight
away. Both quarantines (flee from an attacker, death) also cover the same-area rooms within
3 steps (`quarantine_near()`): attackers roam, and on 11-08 Bachla'naer rats chased it
through #4559, #4563, #4552 and #4558 (four flees at 45,570 xp each, then a death) while
patrols kept walking into the room next to the last one shut. At + 2 it reached L23 with Orc Holdings and the Rock Tunnel Sewers' best rooms still
shut and nothing paying near its level, so they were opened by hand at L23. A mob it chose to
fight is ruled out by its own record instead, so one bad fight doesn't close a good
hunting room (Lost Civilization's garden, with robber flies and beetles) (the shadow guardian under the Lost Civilization temple, #249, beat it
twice in 20 minutes that way).
Trips for water, food or regearing ignore quarantine (at 85%+ hp) when there's no other route, since
being cut off from them is worse (`SURVIVAL_TRIPS` / `QUARANTINE_SLACK` in `dodbot.py`).
Rooms it died in recently are still avoided.
`config.json` → `avoid_ranges` (`{"from", "to", "until_level"}` vnum ranges) quarantines
whole places with aggressive killers, including rooms not yet found, through that level: `until_level` 16 means closed
at L16 and open from L17. These
are hard limits (`avoid_until` on each room): braving and survival trips, which otherwise
accept rooms a level or two too dangerous, still won't pass through them. At L16, braving
had walked it through Knat into the Rock Tunnel Sewers. Now
it lists:
- Scotia's paladin school (#30000–30079), where a grayknight attacks on sight. It was closed until L20,
  reopened at L21, and the grayknight (with the paladin students joining in) killed it at #30032 within
  10 seconds. It is now closed through L25. The airdock (#30080–30087) stays open.
- The Myrlith rat burrows until L16 (reopened at L17): the tunnels (#4552–4565), the Pack (#4566–4569)
  and the breeding/queen/mastermind rooms (#4577–4587). It died there at L12, and the
  rats of Bachla'naer that roam the tunnels cost 6 flees from L13 to L15. The Pack (#4566–4569)
  killed it again at L18. So did the breeding/queen/mastermind rooms (#4577–4587), with a flee
  at #4580 while braving at L18. Both reopened at L21 and failed again within 20 minutes: pack rats
  took it to 89 hp and a recall at 47 hp, and Queen Triara's spells forced 6 flees (~38k xp each).
  Both are now closed through L24.
  If a range closes with the bot inside it, every exit is impassable. It recites a
  recall scroll or supplicates recall, and only walks out if neither is available.
- The shadow guardian's room under the Lost Civilization temple (#249) until L16 (reopened at L17).
- The Town of Knat (#80000–80061) until L16 (reopened at L17). After the bot killed townsfolk there, its
  guards hunted it on every later pass (7 flees, and a recall at 7 hp). It is also in
  `peaceful_areas`, so the bot won't hunt there once the range opens again.
  The four-room corridor from the south gate to the town square (#80000, 80001, 80008,
  80013, then down into the Rock Tunnel Sewers) was opened at L16. The guards had stopped
  attacking ("Greetings brave Cartobot!"), and the sewers held most of the prey it could
  beat at that level.
- The pirate ship Vanisias Vengeance moored at the Blackmoor pier (#9600–9699) until
  level 25. A crewman there attacked on sight at L16, disarmed the bot and took it from
  222 to 56 hp.
- The Town of Blackmoor (#16800–17059) until level 18. It is mapped (255 rooms), but a
  beggar there remembers the bot ("Alas, we meet again, Cartobot!"). It hunts the bot down
  and mauls it for about 35 hp a round, which cost 4 flees at L16 (21.6k xp each). This
  also cuts off the bank and the dark Tyrith, Shadow Wood and Mistwood rooms beyond it.
- The Fields of the Jihad (#5629–5660, north of the Southern Plains beyond Blackmoor)
  until level 30. A wandering shade there did about 283 hp in a single round and killed the
  bot at L19 (#5633) on its first visit.
- All of the Misty Grove of Draywin (#7000–7199) until level 25, after deaths at #7121,
  #7044 (a kobold fighter on the pier) and #7090 (wolves).
- The Sanctuary Lake water rooms (#9733–9768) for good: standing in them drained 115
  movement to 0 in two ticks, and it drowned twice (#9742, #9743).
- The covered bridge into Draywin (#7121, Misty Grove) until level 25. A kobold fighter
  just past it did 215 hp in one round at L19.
- Areas also close themselves. A second death in the same area within 6 hours closes that
  area's known vnum range until 3 levels on (`state.json` → `auto_avoid`, logged as
  `CLOSED`). It's the same as a config `avoid_ranges` entry, and it also covers rooms in
  that range not yet seen. Areas with Hilorex, a trainer or a bank are never closed, nor is
  one whose vnums span more than 400. Deaths are counted per area in `state.json` →
  `area_deaths`. Draywin killed it 3 times, and the Magus Tower and Perawindale twice
  each, before they were closed by hand.
- A closed range also covers rooms not yet found. But an unexplored exit can't say where it
  leads, so on arriving in a closed room the bot steps straight back out and blocks that
  exit. It had walked into the second tower checkpoint (#18072) that way and died.
- The Orc Holdings ogre football rooms (#3177–3179) until level 25. Three ogres hurl rocks
  at anyone who enters, 150 hp in one pass at L20.
- **Outgrown at L23 (11-13):** every mob it can reach pays "You receive 0 experience points" (168 marked `noxp`, none paid since 11-12), and the map has sat at 2009 rooms. Crow Marsh (#21083–21087) and the Northwoods boar room (#21071) in Arravale were closed to L25 by a death on 11-12 while the mind was a Supreme Entity (hitroll −7), and they cut off the frontier at #21072. They were reopened on 11-13 (`map.json.pre-crowmarsh` is the before). The other closures below stand: they come from deaths at full strength.
- **Brave areas (11-14, "relax Mistwood").** Config `brave_areas` (now Rock Tunnel Sewers, under Knat, whose wraiths, lizardmen, rat ghosts and slimes consider about even at L23 and still pay experience) relaxes `kill_level`. There a mob stays prey while its wins at least match its flees plus deaths, and an old death no longer locks it out. The snake (3 flees, no wins) stays out, and so do the mischievous rats (`NEVER_ATTACK`): they run off wounded and come back, cost 50–77 hp a fight with no kill, and their bites gave a fever ("You shiver and suffer", no regen, mental state up to 40) on the first night. The first hour paid a wraith 12,284 xp and slimes 5,039 and 3,584. The wraith (evil) took alignment from −3 to 121, and slimes lower it, so `align_soft` (150) keeps the balance. That wasn't enough: two wraiths in a row went 3 → 128 → 285 and the race trouble (mental state −100) was back at once. Now `align_raise` predicts a mob's raise from the victim alignment its past raises imply, and it skips any mob whose kill would take alignment past config `align_max` (220): the wraith only from about 76 down. While lowering alignment, the street sweep also covers brave areas (the sewers' slimes lower it) and runs before waiting in good rooms. After the 285 overshoot it waited in home-isle raven rooms (#1604, #2249, #2254) for an hour with no kills. A flee there quarantines for 30 minutes only. The sewers are also first in `hunt_areas`, and prey there comes before the armour and weapon hunts. It starts a fight with a brave-area mob only at 90% hp or more: slimes and wraiths cost 100–200 hp a fight, and fights begun at 67–89% cost 6 flees (~137k xp) in an hour on 11-14. Config `avoid_mobs` (now the slime creature) lists mobs it no longer picks fights with: slimes paid about 4–5k a kill but fled about once in six at ~25k a flee. Before a light voyage it fills up on food and water within 40 steps: landing thirsty on 11-14, the water trip took it home by the one-way road and cost a second fare. Below 50% hp after a fight in a brave area it reads a scroll of return instead of walking out: on 11-14 a slime (they lunge at passers-by) caught it at 120 hp on the way to a healer, and it fled four times at 45,570 xp each. It remembers its recall room (`state.json` → `recall_room`, the room a scroll of return took it to, or where one did "Nothing seems to happen...") and won't read a scroll there: on 11-14 it read two in a row at the recall point, 23 cp each. **Fleeing lowers favor** (Gangien, 11-14): favor fell from liked to hated in a day of sewer wraith flees. So it no longer flees from a foe "covered in blood", "leaking guts", "almost dead" or "DYING" while its hp is above 1.5 of the worst round seen and above 15% (except from #10552's defenders); before, it only finished such a foe after a flee had failed. **Favor comes first** ("keeping favor in a good range should always be a priority", Gangien 11-14). While favor is below config `favor_target` (default "liked", `favor_low`), it farms favor (`farm_favor`: kill and sacrifice) before exploring or grinding. It also picks fights only with mobs that seldom make it flee: at most one flee per five wins, never one that killed it. The brave-area relaxation and the sewer-only patrol are off until favor is back, so the sewer wraiths wait. It still fights back when attacked. Farming runs up to `favor_target` and only starts again once favor falls below config `favor_floor` (default "tolerated"; `state.json` → `favor_farming`): favor bounced between tolerated and liked, and the sewer hunting paused at every dip.

**Deity: Aer'isalia (from 11-14).** Under Tecklai, favor fell about 4 per kill-and-sacrifice (−1486 → −2456 over 243 kills in six hours; no change between readings without kills). That fits the SMAUG rule where every favor event becomes −2 once alignment is more than 650 from the deity's: Tecklai's favor rose while Cartobot was at 600–1000 and collapsed once the Half-Troll race kept it near 0–200. Gangien chose Aer'isalia, "Keeper of the Hidden Lore", who favors those who "tread the fine line" between good and evil. `devote` now leaves the old deity first (`devote none`) and logs `deities <name>`. Forsaking Tecklai brought "a terrible curse" that blinded it ("You can't see a thing!"). While blind it rests and re-looks once a minute (`blind_until`) instead of looking every 4 seconds. While a brave area is reachable, the idle patrol stays in it (each room again after 10 minutes, not 30), with no voyages, gates or portals; when every room there was seen lately, it rests. On 11-14 it sailed off and patrolled the Upper Reaches of Apshai (0 xp) for most of an hour, then used two return scrolls to get back. The four-room Knat corridor to the sewer stairs (#80000, 80001, 80008, 80013) and the 22 sewer rooms closed at L24/25 (flees on 11-08) were reopened (`map.json.pre-brave` is the before). Knat stays a no-hunting town; if its guards still attack on the way through, a flee closes the corridor again.
- The Valley of the Rose (#4968–5082) until level 25. A Vampyr Lord that wanders its village
  did 227 hp in one round at #4977 (L19).
- Perawindale and the Tamwich camp (#14100–14148, Aaralae Chateau) until level 25.
  Tamwichian foot soldiers and knights attack on sight. It died at #14104, then again at
  #14107 when it went back for the corpse unarmed. A corpse run now re-equips first
  (`regear`) if it has fewer than 6 items on or no weapon, and skips corpses in closed rooms.
- The High Magus Tower past its checkpoint (#18072–18094, #18074 is the checkpoint) until
  level 28. Two checkpoint sentinels attack on sight. At L19 they disarmed, tripped and
  blinded it and killed it as it fled. The rest of the tower (#18000–18071) is open.
- The Old Citadel Ruins (#1197–1299, east through the Shadow Wood past the River of Night)
  until level 30. A mek ("Intruder Alert!!") did 265 hp in one round as it walked in at L19.
- Becklineon Castle (#70100–70199, north of the plains beyond Blackmoor) until level 35.
  Its guards attack on sight; two disarmed it and killed it from full hp in one round at L19.
Poisoned or bleeding ("You shiver and suffer.") below 30% hp while sleeping, it wakes and
prays for recall. Otherwise it would bleed out where wanderers keep attacking.
Out of movement in deep water ("you choke on a mouthful of water"), it also prays for
recall: sleeping there drowned it at L19 in Sanctuary Lake (#9742). It reads a scroll of
return first, since at low favor the prayer is refused (it drowned again in #9743 that way).
Re-gearing from the armour chest only fills empty slots. If a chest item displaces something
worn, the old item goes back on and the chest item back in the chest. After the 11:44 death
at L18, the chest's medallion had replaced the black crow's feathers, which were then put
away, and a full pack left the Visor of Hilorex behind. `state.json` → `regear_once: true`
queues one re-gear trip.
**Hallucinating.** Starving (or thirst) wrecks SMAUG's mental state: "They're coming to get
you...", "The ground... seems to be squirming...", floor items like "your left hand". `look`
then shows some other room's text under the right vnum ("Inside a Stone Building" for
#1716). Starving in Knat on 11-08/09, the bot stored those views, which erased Hilorex, the
fountain and the armour chest from the map, so it knew of no food and no chest and stayed
starving for 20 hours. Now any of those messages (`HALLUC_RE`) freezes room contents for 10
minutes; vnums and walked exits are still recorded. It keeps hunting while fevered: a
fever can't be slept or rested off (on 11-10 it rested an hour in #1730 with no change),
so the old "walk to a safe room and rest it off" step is gone. A fevered mind can't sleep ("You just can't seem to calm yourself
down enough to sleep"), so it now types `rest` when `sleep` is refused; it used to
stand there "resting". "You feel the end is near." counts as hallucinating too. The inventory is hallucinated as
well ("carrying(1/5)" over five made-up lines such as "(Glowing) IT"), so while fevered it
only eats things that look like food, or what it just picked up or bought, and stops at
"You do not have that item." Hilorex's magic mushroom ("This will
help your hunger, and your mental state") is the cure.

**Mental state.** `score` shows it on the line after "Your body is moving": "You feel great."
is right, and "You are a Supreme Entity." is the worst on the high side (`MENTAL_LINES` maps
SMAUG's lines to about -100..100; hitroll loses |mental|/10). SMAUG mends it a little each tick
only while hunger and thirst are both above 1, and most while resting. Cartobot ate one herring
at "You are hungry" and drank only when thirsty, so it stayed a Supreme Entity (hitroll -7)
for days, and an hour's rest while hungry did nothing. From "Your mind is racing" (20) upward,
`tend_mind` stops hunting. It goes to a room with both water and food (Hilorex's #1716), drinks
and eats until full (`fill_up`, again every 15 minutes), and rests in a safe room nearby (the
Magical Room), checking `score` every few minutes, until it reads "You feel energetic" or
better. After two hours with no mending it backs off for an hour. While the race message
("incompatible with the ideals of your race") still comes and alignment (from `score`, kept
in `state.json` → `alignment`) is above 0, it doesn't rest: fed rest from 14:52 to 15:42 on
11-10 left it a Supreme Entity. It hunts instead, and `prey_ok` lets it kill the mobs that
lower alignment (sprites in #208, −50 a kill). For that, the Lost Civilization garden
(#204, #205, #207, #208, #209, #211) was reopened at L23 on 11-10. A death there at L22 had
quarantined it to L24, but crawlers were 350 wins and 3 flees and everything there considers
easy. It didn't work: three sprites attacked together, at hitroll −7 it missed almost every
swing, and at 140/320 hp it fled (−45,570 xp). The flee quarantined the 13 rooms around #208
to L24 again. `identify` is skipped while hallucinating (it tried "your gravestone") and for corpses (a scroll went on "the corpse of a wandering bard" on 11-14).

**Alignment history.** Each mob keeps every kill's pull (`align_hist`: [alignment before,
change]). `align_pull` judges it by the SMAUG rule: a victim lowers alignment when its own
alignment is at least ours − 500. So a mob that lowered it at A lowers it at any alignment
below A, and one that raised it at B raises it at any above B. Knat's citizens lowered it at 816
(−40). The bot kept only the last kill, and a later +1 at 776 dropped them for good. Now they
count as good prey from 816 down, on foot, with no fare and no defender. The plan is the
children (#10552) from 1000 to about 815, then citizens from there. Histories were rebuilt from
the logs on 11-12 (`state.json.pre-alignhist` is the before). A single kill that raises it no
longer drops a good room. In a good-prey room it fights the child to the end (fleeing only below 30%, or at twice the
worst round) and flees as soon as the child is dead if anything is still fighting it. Fleeing
below 75% left the boy alive. Any flee there, from a chosen fight too, quarantines the room (and so does a flee in an
`align_towns` town such as Knat), so the retreat route avoids it, and the room reopens after 30 minutes (`state.json` →
`reopen`). **Coin farming** (`saving_for_fare`, `state.json` → `coin_farming`) switches on when purse +
bank can't pay one trip (fare + 20 cp), or at the cap with less than five trips' worth. It
switches off at 5 × 50 + 20 cp. While it's on, it grinds beaten-often mobs for coins even below
the cap, and doesn't sail or sit resting. On 11-12 a death left it at 950 with 0 cp, unable to
grind or sail, so it rested for an hour. Five trips cover about four child kills (1000 → ~815),
after which Knat's citizens lower it on foot. Coin farming stays off while a mob that lowers alignment can be reached on foot
(`good_on_foot`): at 667 on 11-12 it went coin farming with Knat's citizens in reach. Knat's 13
rooms quarantined to L24 by a flee that morning were reopened (`map.json.pre-knat` is the before). `good_on_foot` counts only rooms the hunt may fight in (`good_huntable`: not safe, no guard) or town streets to sweep. Knat's citizens wander, and at 23:00 on 11-12 the map showed them only in safe shops and beside a guard. Coin farming stayed off, and with 30 cp (no fare) it slept at #1730 for 50 minutes. **Town sweep:** when a known-good mob was last seen anywhere in an `align_towns` town (`good_areas`), the hunt walks that town's open streets (`sweep_room`: not safe, no guard, within 60 steps), each at most once in 10 minutes, and attacks what it finds. Below the cap a good-sounding no-experience mob whose pull is unknown (a farm hand, a resident) gets one trial kill to measure it; a raise blocks it from that alignment up. **Pursuit:** Knat's townsfolk flee wounded ("a citizen of knat leaves south. … flees head over heels!", `FLED_RE`). The fight was counted a win with no kill, so a bard, a citizen and a farm hand in a row left alignment at 667 (11-12). While lowering alignment, the bot now follows the fleeing foe one room (`pursue`, if that room is huntable and hp ≥ 60%) and fights it there. **Raise estimate:** a raise of d at alignment B below the cap puts the victim's alignment at about B − 500 − 20·d (÷4 below 350), so `align_pull` reads it as raising while ours is above that + 500 and lowering once we're below it. The farm hand (+5 at 603, +4 at 588, so it's about 0) was getting a new trial kill every few points; now it waits until about 463. An unchanged reading below 1000 (the foe fled) is no longer recorded. Rooms in `align_towns` are no longer added to `good_rooms`: on 11-13 it waited 20 minutes at a time in #80014 and #80035, where sweeping Knat's streets finds more (`state.json.pre-knatgood` is the before). **Done on 11-13:** the street sweep took alignment from 566 to 3 between 00:43 and 02:07. The race trouble last came at 261 and had stopped by 196, and the mental state read "You feel great" at 02:04, after 81 minutes. To stay under the race's limit, from config `align_soft` (default 150) up it skips mobs known to raise alignment, as it does while troubled. Below 350 an evil victim raises it fast (an orc at 0 adds about 125). Knat's guards stay hostile after the killings (a gear hunt through Knat cost 3 flees at 02:28), and the flee quarantined Knat to L24 again. Before an alignment voyage it fills up on food and water within 40 steps (Hilorex's #1716).
From #10552 the nearest water is Hilorex's fountain by the one-way road home, so thirst ended each
wait with another fare. After paying it waits for "We have docked" (up to 2 minutes): on 11-12 it
paid, then walked off hunting before the ship sailed. While waiting at a good room it runs no errands (shopping, identify, gear, target or
bank trips): a trip for return scrolls walked it off #10552 at 17:48 on 11-12. Known-good prey is judged by its wins alone while alignment is being lowered, and never
counts as a strong bystander. The older lady's flees and death had been charged to the children,
so the boy needed "L29" and it rested beside him. On 11-12 it fought #10552's older lady from 267 to 126 hp, fled, and the walk to a
healer led back through #10552, where she took it to −10.

**Killing good things.** Gangien's fix for the alignment (11-10). In SMAUG, at alignment 1000 only a
victim of 500+ lowers it (50 a kill; the sprites' −50). At 500 or less, every kill of a mob more
than 500 above it (good or neutral) pulls alignment 1/20 of the way toward 0, and 1/4 once inside
±350. `learn_alignment` keeps each mob's last pull (`align`) and the alignment it was measured at
(`align_at`), and logs "alignment A -> B killing ...". While the race message keeps coming,
`prey_ok`:
- skips mobs that raised or kept alignment;
- hunts no-experience mobs known to lower it;
- gives a no-experience mob whose pull is unknown, or was measured 150+ away from the current
  alignment, one kill to find out.

The usual "can it win" (`kill_level`) checks still apply. In `grind`, this alignment hunt runs before the
gear hunts, which had taken every step (no kills from 18:23 to 18:42). It goes after beatable prey
in this order: mobs known to lower alignment, then mobs whose names sound good (`GOOD_HINT`:
children, priests, sprites, fairies, deer...), then any untried 0-xp mob. The log line is
"alignment hunt (kind): N steps to #room, alignment A". It found nothing for an hour on 11-10 because `consider`,
re-run while hallucinating, gave garbled replies. Those scored 6 (unrecognised), and a giant ant
beaten 77 times then counted as a "strong bystander" in every ant room. Now `consider` results
aren't saved while hallucinating, and `strong_bystander` ignores mobs beaten 5+ times with no
deaths and few flees. The walkable mobs it tried at L23 (velvet ants, centipedes, giant ants, a mosquito) didn't
lower alignment, so towns are open too ("yes you can kill npcs", Gangien 11-10). While alignment
needs lowering (`align_hunting`), `town_open` lets it hunt good-sounding townsfolk (`GOOD_HINT`:
citizens, residents, farm hands, beggars, bards...) in `peaceful_areas` rooms with no guard
(`GUARD_RE`): Knat's guards had cost 4 flees in one visit. Other town mobs stay off-limits. Only towns in config `align_towns` (default
"Town of Knat") are hunted this way: in Blackmoor on 11-10 a decrepit old beggar took it from
320 to 110 hp, then something else there took it to 10 hp (two flees, ~62k xp). When nothing good can be reached on foot,
the alignment hunt sails (`try_voyage(want=...)`). It takes only a fare whose landing leads on
foot to a room with beatable good prey: known to lower alignment, or good-sounding, with no
strong bystander. Kills pay the fare (about 5 cp an orc thief, via autogold), and a voyage
needs fare + 40 cp (config `voyage_reserve`; it was 100, which kept it home with 143 cp for an hour on 11-13 while every mob on the isle paid 0 xp and Mistwood's lizardmen, rat ghosts and wraiths across the water still pay; a light trip keeps 20) (fare + 20 while lowering alignment, when it can't grind for coins). The children in #10552 (Southern Plains of Tyrith, 8–10 steps from the
Blackmoor landing) are the target. The traveling merchant rated 8 in their room no longer
counts as a strong bystander (`HARMLESS_BYSTANDER`, "go for it anyways", Gangien 11-10). The
bunny (#9724) and servant girl (#18012) can't be reached from Blackmoor or Myrlith Isle. The identify-scroll trip no longer sails when it can't raise
the money it needs (the scrolls, `SHOP_RESERVE` and a fare). On 11-10 it paid two Blackmoor fares
in three minutes with 115 cp and couldn't shop, spending what kills had earned. A voyage that purse and bank together can't pay for no longer walks to the bank, and
`withdraw` never asks for more than the bank holds. `bank_balance` reads only the
"In the bank :" part of `gold` (it had read the purse's 100 cp as the bank's 4). Short of the fare on 11-11, every grind step
walked to the bank: 15 trips in 30 minutes and no kills. While alignment needs lowering and purse + bank can't yet pay a fare plus 100 cp
(`saving_for_fare`), `prey_ok` also takes no-experience mobs beaten often (3+ wins, no deaths, at
most one flee per 5 wins) for their coins ("it can kill enough mobs to get the 200 copper",
Gangien 11-10). That includes mobs whose kills left alignment unchanged at the 1000 cap. It took
prey from 7 rooms to 86; with only orc thieves and gear mobs it earned ~30 cp an hour. It worked on 11-11: 184 cp in an hour, the voyage, and the little girl (1000 → 950) and
boy (950 → 903). Then orc thieves (+20 each below the cap) took it back to 1000. So coins only
come from mobs that raise alignment while it is at the 1000 cap, and the armour hunt skips them
below it. Rooms where a kill lowered alignment go in `state.json` → `good_rooms`. The hunt goes
back to them (sailing if needed), and in one it waits for a respawn for up to 20 minutes after
the last kill, since the ship back costs 50 cp. Within that window it always walks back to the room after errands such as a drink
(once it sailed home instead). The wait runs from the last good kill or from arriving by the hunt, whichever is later (on
11-12 it landed, found no children, patrolled into Arravale's Crow Marsh and died). While waiting it
`look`s before each 2-minute rest and attacks good prey that has come back; resting alone never
refreshed the room. The arrival time is kept per session, not re-armed by the wait itself: re-arming it on
arrival kept it waiting an hour in Knat on 11-12, where citizens no longer lowered it. A kill
that raises alignment in a good room drops the room from `good_rooms`. Below the cap, with no good prey in reach, it rests in a safe room
rather than patrolling: aggressive ravens in the tropical forest took it from 810 back to 1000 in
self-defence on 11-12. At the cap it grinds coins until it has enough for four fares (4 × 50 +
20 cp), since one trip's worth left it broke below the cap. The hunt's order is: mobs known to lower alignment in sight, then `good_rooms`
(go back or wait), then good-sounding and untried mobs no more than 25 steps away, then a
voyage. On 11-11 it landed in Blackmoor for the children, set off 53 steps for a good-sounding
Knat townsman instead, was caught in Blackmoor's streets (#16891) and died. Its favor was too
low to pray for recall or the corpse, so it re-geared from the chest. Below the 1000 cap only good mobs help: a victim more than 500 below us raises
alignment (ravens took 858 back to 944 on 11-11). So the alignment hunt tries untried mobs
only at the cap. #10552 works but is costly: after each child dies the traveling merchant
attacks (two flees, ~91k xp, for −45). The bot then quarantined the room to L24 itself. On 11-12 the 15 rooms around #10552 were reopened (`map.json.pre-reopen` is the
before), and a flee from an attacker no longer quarantines a `good_rooms` room while alignment
is being lowered. Below the cap `align_safe` lets it start fights only with mobs known to lower
alignment, or good-sounding ones not yet measured there. That covers `prey_ok` and the armour
hunt, so gear and coin grinding pause while it's being fixed. On 11-12 gear hunts killed Tom
and Will Stoutly and a hobgoblin sergeant, taking 778 back to 820. The
children in #10552 (Southern Plains of Tyrith) are no longer marked `never`. From 40 either way it also
counts as hallucinating (made-up rooms and inventory), and an `eat` that no keyword matches
counts as a hallucinated item, not a meal. A room's contents are still stored while hallucinating when the view's
room name matches the mapped one; only mismatched views (some other room's text) are skipped. At ~100 SMAUG often won't find even real food ("You
stop reaching for it as it screams out at you in pain!"), so while hallucinating `fill_up` ignores
the inventory: it eats only what it just picked up or Hilorex conjured, by that keyword, retrying
until "You enjoy ..." or "You are too full to eat more". The log shows "mental
state: ..." each time it changes.

An attack answered "In your dreams, or what?" (asleep) now wakes and stands it first. On 11-11 it
typed `kill field` 574 times asleep in #4591 while starving.

Logged in to Limbo (#2, after the server came back on 11-11) it types `myrlith`, which the room
says "will take a person back to the Isle of Myrlith".

It makes one attempt to recover its corpse. If it is devoted to a deity (`"deity"` in
`config.json`; Cartobot follows Tecklai), it first tries `supplicate corpse`, which costs
favor, to have the corpse brought to it. The devotion is made once, on login, because
switching deities costs 1000 favor.

Favor pays for both supplications, so the bot keeps it up. It sacrifices every corpse
it makes ("Tecklai takes note of your sacrifice.") and checks favor with `worth` every
5 minutes. When a supplication is refused ("Your favor is inadequate"), that favor level
is saved as `favor_short` in `state.json` (by default `tolerated`). While favor is at or
below it, the bot hunts easy mobs to sacrifice before going back to exploring. It
counts mobs that no longer give experience as prey too, since sacrifices pay favor anyway
(never in `peaceful_areas`). Mobs that still pay experience come first, however far away.
Mobs that don't are hunted only within 15 steps; past that it explores instead. From
02:00 to 03:00 on 2026-11-05 it made 296 favor trips, almost all to 0-xp ankhegs and
ants, and gained no experience. Favor words are ranked in `FAVOR_RANKS`, and
an unknown one is logged as a warning.

A Half-Troll's race is troubled by too good an alignment: "Your actions have been
incompatible with the ideals of your race. This troubles you." arrives every tick at
1000, and on 2026-11-07 favor fell from loved to ignored in two hours while favor
hunting killed evil orcs for corpses (each raising alignment further). After each win
the bot reads its alignment from `worth` and keeps that mob's effect as `align` in its
`mob_stats` (at the 1000 cap an unchanged alignment counts as raised). For 15 minutes
after the message (`race_trouble` in `state.json`) it won't attack mobs that raise it. Nor does it
hunt for favor then: favor fell from ignored to shunned on 0-xp sacrifice kills that each risked
a 45k-xp flee.

While its hitroll (read from `worth`, kept as `hitroll` in `state.json`) is under 5, or its
weapon scores under 60% of the best it has wielded (`best_weapon`, the war spear's 16), every mob
counts as two levels harder to beat: its records were earned with better gear. After losing
the war spear with its corpse (hitroll 15 → −5) an ogre took it to 30 hp and a carrion
crawler, easy prey until then, to −1. With a weasel's jaw (8.5) and hitroll 8 the hitroll
test alone let crawlers and bats in Lost Civilization cost it nine flees and 410k xp in an hour.
The wielded weapon's name is read without any of the parentheticals in front of it, both
the condition and item flags like `(Magical)`. Identified items are looked up the same way.
Until 11-17 the `equipment` parse kept "(Magical) a war spear", which matched no identified
item. So the spear scored 0, every kill level got the +2, and the gear grind walked 49 steps
every 20 minutes to kill the witch doctor for an ash staff. It took the staff 30 times
and dropped it each time as worse than the spear. It also hunted a second war spear.

## Bank

Blackmoor has a bank, and Knat has one too (Laris, the Banker, in the Knat Depository,
#80059). A bank is any room with a banker or teller NPC in it; they're listed in
`state.json` → `banks`. The bot deposits its money before adventuring. Hungry with under 5 cp and nothing to eat (a death leaves its coins in the corpse), it withdraws 300 cp (`BANK_KEEP`) first, since Hilorex and the food shops want coin. It does the same when Hilorex turns it away for want of a copper. Every 10 minutes,
if it carries more than `BANK_KEEP` + 300 copper (300 is kept for food and ferries) and
a bank is within 60 steps, it walks there and deposits all platinum, gold, electrum and
silver, plus any copper beyond `BANK_KEEP`. While it carries more than that it looks every
minute instead. Knat's bank sits behind quarantined streets, Blackmoor stops last 2–3 minutes,
and on 11-17 the mischievous rats in the lower sewers (SMAUG's spec_thief, which steals
silently from a sleeper) took its purse from 2,672 to 1,201 cp in two hours. In a town that has a bank (Blackmoor) it looks every tick: on one Blackmoor stop it bought lanterns 50 s after its last look and walked home with 909 cp. `gold` shows the bank balance. It's read
before and after, and saved as `bank_text` / `bank_cp`. When it can't afford a ferry
fare, it withdraws the shortfall first. The exact deposit/withdraw syntax isn't known
yet, so it tries `deposit 5 gp`, `deposit 5 gold` and `deposit 5` in turn, logging each
reply. At the First Bank of Blackmoor (#16894, Dracos the Banker), `deposit 2555`
worked ("You give Dracos, the Banker 2555 copper pieces.").

## Title

The bot's `title` shows its current immediate goal, so `who` reads like
"Cartobot is hunting in Lost Civilization". `set_goal()` in `dodbot.py` sets it at
each decision point: exploring, hunting, patrolling, braving danger, re-rating mobs,
resting to heal or for respawns, food and water, training, corpse recovery, earning
favor, praying for rescue, and setting sail. The title is sent only when the goal
changes, at most once every 10 seconds; a change inside that window goes out from the
next tick. Titles are cut to 50 characters, as SMAUG does. A level-up resets the title
to the class title ("the Swordmaster"), so the bot sends its goal again afterwards.

## Tells

When a player sends Cartobot a tell, it answers between actions:

| tell | reply |
|---|---|
| `!quote` | a random quote from 100 historical quotes (`quotes.py`) |
| `!summary` | three tells: power (level, hp, xp to level, kills, deaths, weapon, best skills), exploration (rooms mapped, exits left, healer/danger rooms, location), other (uptime, total xp, favorite prey, hunger/thirst) |
| `!cmd <command>` | **owner only** (`"owner"` in `config.json`, default Gangien): runs the MUD command and tells back the first ~300 characters of output |
| anything else (e.g. `!help`) | the list of commands, plus a second tell with the maps/stats URL if `"web_url"` is set in `config.json` |

It only answers names that appear in `who` (the owner is exempt, in case they're wizinvis), so NPC tells like Gurg's or Hilorex's are
ignored. It sends at most 6 replies a minute to any one player. To add a command, add it
to `TELL_COMMANDS` and handle it in `handle_tells()` in `dodbot.py`.

## Files

| file | contents |
|---|---|
| `map.json` | every room: name, description, exits → room ids, contents, danger |
| `state.json` | kills, deaths, XP, mob keyword/consider cache, per-mob fight record, skills, shops, loot and floor items |
| `logs/bot.log` | decisions (new rooms, fights, level-ups, travel) |
| `logs/session.log` | raw MUD text (the login password is written as `********`); cut back to its last 4 MB whenever it passes 20 MB |
| `logs/bot.log.1` | the previous `bot.log`; `bot.log` rolls over at 5 MB |
| `html/index.html` | the character: level, kills, deaths, xp, deity/favor, money, skills, fares, most-killed mobs |
| `html/areas.html` | every area seen: vnum range, rooms, unexplored exits, danger rooms, no-xp status, map links |
| `html/vnums.html` | every room by vnum: name, area, exits (with target vnums), flags, visits; filterable |
| `html/mobs.html` | every mob seen: keyword, kill level, wins/flees/deaths |
| `html/items.html` | every item known: sold where and for how much, dropped by which mob where, or seen lying in which room, with its identify stats; filterable |
| `html/cartobot-src.zip` | the source (`dodbot.py`, `render_map.py`, `html_pages.py`, `quotes.py`, `html.sh`, this README), rebuilt each run and linked as "Source" on every page; never `config.json`, `map.json` or `state.json` |
| `html/maps/map.html` / `html/maps/map.dot` | rendered map of everything; map.html links to each area |
| `html/maps/<area>.html` / `html/maps/<area>.dot` | one map per area; exits into other areas show as dashed "to <area>" nodes in the DOT file |

## Mapping notes

The prompt includes `%R`, which shows mortals the room vnum (`<#1609>`), so rooms in
`map.json` are keyed by vnum and identical-looking rooms are never confused. Reverse
exits are assumed until walked, and corrected if wrong. A walked exit that once leads somewhere else
is left alone, since the bot may have been moved (a summons, a transfer). Twice running,
though, the exit is updated: Crow Marsh's exits change, and #21087 south went to #21084 98
times while the map still said #21088, so every walk out of the marsh failed. Both times must land in
the same room: replies lagging a command behind once showed #2200 east going to #2200 and then to
#1600 (really its north), and the rewritten exits shut the bot inside Hobgoblin Keep. Likewise an
`equipment` reply that doesn't arrive leaves the wielded weapon as it was rather than reading as bare hands. An exit is marked as a wall
(`"X"`) on "Alas, you cannot go that way." only if the prompt after it shows the room
the bot thinks it's in. When replies lag a command behind, the refusal may come from
the next room. Then the bot re-places itself instead (this had walled off #61011 and
#16320, forcing recalls out). An exit it has walked before is never turned into a wall by one refusal: in a
lag cascade it can be wrong about its room without the prompt showing it, so it
re-places itself instead. If the same room refuses the same walked exit 3 times, the exit is
blocked until the next level, and a later successful walk clears the block. In the dark Upper
Reaches, #16311 west was refused 3,500 times in an hour while the bot starved. Each room also
records its area
(from `where`). `state.json` → `areas` lists every area seen with its vnum range and room
count. A new vnum inside one known area's range is assigned to that area without
asking `where`. A view whose room name doesn't match the name already known for that vnum isn't stored. Breaker the Bouncer throws you out of the Blackmoor stone building (west of #16835) down to Hilorex's #1716, and the prompt already reads #1716 under the building's description. On 11-17 that view replaced Hilorex in the map, so "no food known" followed, and a scroll of return was read in the sewers 33 steps from his food. The older description-hash map
(which merged and duplicated look-alike rooms) is kept as `map.sigs-old.json`.

## Known limits

- An unexpected error in one tick is logged (`step failed; carrying on` with the
  traceback in `logs/bot.log`), and the bot re-places itself and carries on instead of
  exiting. Below 0 hp `look` fails ("You are hurt far too bad for that."), so after a
  recall at negative hp it waits for regeneration before it knows where it is.
- It only finds standard compass/up/down exits. Portals, `enter` keywords and
  ships aren't explored.
- The consider-text scoring was tuned on the few phrasings seen so far. New
  phrasings are logged in `state.json` → `consider_unknown` and treated as dangerous
  until added to `EXP_PHRASES` / `STR_PHRASES` in `dodbot.py`.
- Climb exits ("You start to climb... but lose your grip and fall!") only work with the
  `climb` skill, so the bot practices it right after long blades. A room it fails to climb
  out of is marked as a pit: the exits into it are blocked until climb reaches 50% or
  five levels pass. Pits hide a scroll of flying, and flying gets past any climb, so when a
  climb fails the bot `search`es (it practices search too), picks up the scroll, `recite`s
  it and climbs out. Failing that, it retries the climb at most once every 30 minutes at 0%
  climb, and otherwise waits for `supplicate recall` (needs favor) or a transfer.
- A fall ("falling down") into a room with no known way back is a one-way drop, and the bot
  never walks it by choice. The exception is when there's no other prey in reach: if a recall
  is ready and favor isn't short, it jumps down to hunt, then prays its way back out. That
  is how it reaches the lower Rock Tunnel Sewers, where the mischievous rats, skeletons
  and rat guardians were the only prey it could beat at L16.
  The death room #90666 (two skeletons) is the only way through the lower sewers. It was
  reset from 18 to 0 so the rat rooms beyond can be reached. The skeletons only join a fight
  started in their room, and the strong-bystander rule stops the bot from starting one.
  **The way back up is paid for before the jump (11-17).** A prayer costs about 450 favor
  (1206 → 773, 866 → 416, 769 → 319), and sacrifices win back only about 300 in two hours. So
  it jumps only while carrying a scroll of return (23 cp) or with favor at "respected" or above.
  Every desperate exit (no food or water, too hungry to sleep, no way out) reads a scroll
  before praying. It never prays at the recall point (`recall_room`, #1730), since that only
  moves it to where it stands. On 11-17 a scroll had just taken it there and it prayed
  anyway, liked → tolerated for nothing. With nothing left to explore, `farm_favor` also
  walks any distance to 0-xp prey. Before, it gave up past 15 steps and rested in the sewers,
  and favor sat at tolerated for 1.5 hours.
  Rooms below the drop are only seen by going down, so once hunted clean the map showed them
  empty for good. On 11-17 it rested 52 times in two hours with one kill. Now, when the upper
  brave rooms are all fresh, it drops in again to look at brave rooms below that haven't been
  seen for 45 minutes ("patrolling below the drop"). That needs the same paid exit, a ready
  recall, favor not short, and at least 90% hp and 50% movement.
  **Return scrolls are restocked by ship (11-17).** No shop on the home isle sells them;
  Blackmoor's #17013 does (23 cp). Scrolls had only been bought on the way, when an
  identify-scroll trip happened to sail there. After the one scroll went on a lizardman trip
  at 12:43, it rested in the upper sewers for over 70 minutes with no kills and 975 cp
  in its purse. Wraiths were out because alignment was 210, near `align_max`. Now, with no
  return scroll and no shop it can walk to, `shopping_trip` sails to the seller's port if
  the purse covers the fare, 4 scrolls and `SHOP_RESERVE`. It buys on landing and the walk
  home is free. It keeps 4 instead of 2. When a ferryman says "In just a second..." (the
  ship isn't in, and no coins change hands), it waits at the gangway and offers the fare
  again every ~10 s for up to ~90 s. Before, it walked off at once, as it did at 13:01 on
  11-17. The first such trip (14:34) docked and then went to the wrong shop. Right after a
  restart the inventory list was empty, so the bag of holding looked missing, and it walked
  to Brilath's (#17015, bags) instead of the scroll shop (#17013). It bought nothing there,
  and the 30-minute shopping gap then let it walk home. Now `shopping_trip` reads the
  inventory first. A shop where it buys nothing is skipped for 30 minutes (its recorded list
  is stale). If something is still missing that another reachable shop sells, it goes there
  at once. `have()` also counts stacks: "a scroll of identify (5)" counted as 1, so each
  visit bought 2 more toward 3, and with 4 return scrolls wanted it would have kept buying
  those too.
  **One return scroll stays in hand (11-17).** At 16:11 a long snake (aggressive, roams the
  lower sewers) joined a lizardman fight. Once the lizardman died it fled at 115 hp (45,570 xp).
  Then it spent about 6 s on look, inventory, `look in bag` and `get return bag`, the
  snake followed, and the recite became "You recall from combat! You lose 151900 exps."
  `stow()` now leaves one scroll of return in the inventory. Each tick takes one out of
  the bag if none is in hand. If something is fighting it when it is about to recite,
  `recite_return` flees first (up to twice), since a flee costs 45,570 and a recall from
  combat 151,900.
  **The kill tracker (11-17).** SMAUG keeps a per-player list of the last N kinds of mob killed
  (`pcdata->killed`, N = (level+3)×25/50, so 13 at L23), each with a count. `xp_compute` cuts a
  kill to (20−times)/20 of its worth, halves that past 10 kills, thirds it past 15, and pays 0
  from the 20th. A kind drops off the list only after N *other* kinds have been killed. On
  11-17 lizardmen paid 11k, 8k, … 4641, 2015, 1129, 615, 154, 0, 0. The bot then marked them
  `noxp` ("no experience from … any more") for the rest of L23 and rested in the sewers for
  1.5 hours. Many of the 155 `noxp` marks at L23 may be this cap, not a level gap.
  The bot now mirrors the list (`state.json` → `killtrack`, `[short name, count]`, newest
  first) from every "X is DEAD!!". With no list in the state, it rebuilds one at startup
  by replaying `logs/session.log`; this time lizardmen came out at 24. Config
  `killtrack_size` overrides N. `pays_nothing(line)` replaces the plain `noxp` test in
  `prey_ok` and `farm_favor`:
  - A kind with 16 or more kills on the list counts as paying nothing (1/12 or less, then 0).
  - A 0-xp kill at 20 or more is logged as "kill cap", not marked `noxp`.
  - A `noxp` mark made before this (no `noxp_checked`) gets one more kill while the kind is
    off the list. That tells a level gap from the cap; a kill that pays clears the mark.
  - While a kind that paid ≥3000 (`state.json` → `best_xp`, seeded from the log: lizardman
    12,758, wraith 12,118, muck monster 21,740, rat ghost 8,483) is near the cap, `noxp` mobs
    of kinds not on the list count as prey. Each new kind pushes the capped one down, and
    sacrifices still pay favor.
  When "You are carrying(4/5): Nothing." hides the inventory (mental state ~−90 at 16:49 on
  11-17), `recite_return` now tries `get return bag` and `recite return` by name. Before,
  it prayed (~450 favor, favored → liked) with a scroll in its pack.
  **Rotation patrol and a gated drop (11-17, 20:30).** In the two hours after the tracker went
  in, it made 3 kills and rested 43 times, with the lizardmen three new kinds short of
  leaving the list. The idle patrol only walked the sewers, so it never met new kinds. And
  "patrolling below the drop" went down three times, a scroll each, to capped lizardmen.
  Coins fell to 62 cp after two Blackmoor trips. Now:
  - The low patrol goes only while a mob last seen below the drop (in a room it may enter,
    with no strong bystander, and not also seen upstairs, unlike rat ghosts and wraiths)
    passes `prey_ok`. At the cap, lizardmen don't.
  - While `rotation_wanted()` is true and every sewer room is fresh, it patrols rooms
    outside the brave areas not seen for `PATROL_GAP` (30 min, hunt areas first, ≤80
    steps; "rotation patrol") before resting.
  **Corpse looting loops (11-17).** Only 5 items fit in the inventory, and `get all corpse`
  stops quietly at the fifth. After the 21:43 death (a large golem joined a lizardman fight at
  #90646) the prayed-back corpse gave coins, two bracelets, leggings, boots and a cloak. The bot
  wore them and went to sleep, leaving the war spear, visor, cuirass, rings, bag of holding and
  the rest in the corpse. `loot_corpse()` now repeats get all, wear all (stowing scrolls if the
  inventory is full) until the corpse gives nothing, then logs what's left (`look in corpse`).
  Both the prayer and the walk back use it. A walk back of 5 steps or fewer skips the
  newbie-chest regear, whose gear would take the empty slots first. The 21:43 corpse was emptied
  at 21:52 this way.
  **A full inventory no longer sends it sailing for a light (11-18).** At 23:50 on 11-17 the
  lantern burned out with a spare in the bag, but `get lantern bag` said "you can't carry that
  many items" (5/5). In the dark only magical items are listed, so the four others (food, the
  scroll) were invisible. It paid a 50 cp fare to Blackmoor, held the bag's lantern on landing,
  and walked home. Now, on "can't carry", `light_trip` stows scrolls and blindly puts food
  (steak, haggis, apple, …, then "scroll") into the bag until the light comes out. If it still
  can't, it logs it and doesn't sail.
  **Alignment model: toward the victim's alignment (11-18).** From 00:31 to 02:29 on 11-18 it
  made 0 kills with return scrolls in its pack. `align_pull` had read one entry, lizardman
  +87 at 117 (another mob dying in the same fight), as "raises alignment at anything above 117".
  With alignment at 211, every lizardman was skipped as a raiser, although its other 11 kills
  all lowered it (−18 to −51). The kill histories fit a simpler rule: each kill moves
  alignment toward the victim's, by (victim − ours)/4 while |ours| ≤ 350 and /20 above.
  Examples: lizardman −51 at 207, −18 at 75 → victim ≈ 3; wraith +139 at 57 → ≈ 620; little
  boy −50 at 1000 → ≈ 0; Knat citizens ≈ 3. `victim_align(line)` takes the median of
  `at + div×change` over a mob's kills, skipping kills clipped at ±1000, so one stray entry
  can't flip it. `align_pull` and `align_raise` use it, and the old rules remain only for
  mobs with no usable history. At 211, wraiths now predict +104 (over `align_max`, skipped)
  and lizardmen −52.
  **Failed recites and idling below the drop (11-18).** "Nothing seems to happen..." is also a
  plain failed recite. At 04:02 one failed at #90691, below the drop, and `recite_return` made
  that the recall point, so the prayer that followed was skipped as pointless. A second recite
  happened to work and reset it. Now that message sets `recall_room` only while none is known;
  otherwise it reads once more. Also, from 03:06 to 04:02 it patrolled the empty lower sewers
  (27 rests, 0 kills) until hunger sent it up, while alignment was 51 and wraiths upstairs were
  fair game. Now, once it has been idle below the drop (no walk to `recall_room`) for 20
  minutes with no kill, it reads a scroll out ("nothing below the drop").
  **Two scrolls before the drop (11-18).** At 06:50 the bot's only scroll failed below the
  drop, so it had none left. At 07:06 hunger made it pray its way up (~450 favor, respected
  → tolerated). The paid exit now means two scrolls, or one plus favor at "respected" or
  above. The Blackmoor scroll trip now starts at one scroll left instead of none.
  **#90691 is a no-recall room (11-18).** All five "Nothing seems to happen..." recites were at
  #90691 ("The Beginning of The End", where the drop lands), and every recite elsewhere worked.
  At 09:47 three in a row failed there and it prayed (liked → tolerated). `state.json` →
  `norecall` lists such rooms (seeded with #90691, and learnt after two failures in one room).
  Before reciting in one, `recite_return` walks up to 4 steps to a room not on the list.
  **Light before favor, and more spares.** At 10:05 it was in Blackmoor buying scrolls, and at
  10:08 it landed there again for a lantern. Both times favor farming walked it home before it
  reached the light shop, so it paid 3 fares in 8 minutes (150 cp). While the light slot is
  empty, `light_trip` now runs before `farm_favor`. Config `light_spares` went from 8 to 20
  (3 cp each): 8 lanterns lasted only a few hours, and each new one costs a 50 cp voyage.
  **Food keywords and inedible marks (11-18).** `item_kw` made "s" from "a slice of
  wayfarer's bread", and `eat s` found a scroll: "You try to nibble on a scroll of
  identify...". `use_item` cached the keyword as a hit. The bot bought Hilorex's 1 cp food 176
  times without eating it, 177 cp → 0. Then, broke and hungry in Hilorex's room, it prayed to
  be moved next door (liked → tolerated). By then `state.json` → `edible` also had apples,
  bread, haggis, steak, rations and the rest marked inedible. Some came from that reply. Others
  came from eats that found no keyword in the dark or under a bad mental state, where it
  marked the food inedible for good. Now:
  - Keyword guesses drop "'s" and one-letter words, and `use_item` drops a cached keyword
    shorter than 2.
  - An eat that nibbles some *other* item tries the next keyword, and isn't cached or counted
    against the food.
  - A shop-type food that can't be found is skipped for 10 minutes (`food_skip`), not marked
    inedible.
  - The bad marks and cached "s" keywords were cleared (`state.json.pre-eatkw`).
  `recite_return` also retries twice on "You go to reach for it, but pick your nose
  instead." (mental-state fumble), and `supplicate_recall` won't pray within 8 steps of the
  recall point.
  **No exploring voyages while short of favor (11-18).** At L24, Blackmoor rooms closed until
  L24 count as unexplored again. At 14:08, while farming favor, the grind's generic
  `try_voyage()` sailed there; on landing, `farm_favor` walked it 50 steps home through
  Breaker's building. Now that voyage waits until `need_favor()` is false.
  **Lower-sewer gate, docking wait, gear fare (11-18, `dodbot.py.pre-lowgate`).**
  - The "patrol below the drop" step was skipped whenever nothing the map showed below
    passed `prey_ok`. Once the lizardmen were killed, only mischievous rats (not prey)
    showed down there. So from 14:37 to 16:29 it rested upstairs, with 6 kills, liked
    favor, two scrolls, and the lizardmen off the kill list. Now only a capped money-maker
    (`pays_nothing`) seen below blocks the trip.
  - `try_voyage` waits up to 600 s for "We have docked", instead of 120 s. The crossing
    takes from about 130 s to over 5 minutes (23:15-23:20 on 11-18 outlasted a 300 s
    wait, `dodbot.py.pre-dockwait`). #50800 is the ship's cabin, so a timeout only sets it
    wandering the ship until the sentry escorts it off.
  **Coin prey while too poor for scrolls (11-19, `dodbot.py.pre-coinshort`).** From 00:27 to
  02:29 it had 0 cp and no scroll of return. With no scroll it can't go below the drop, so
  it patrolled the empty upper sewers: 0 kills, and "no copper for food" at Hilorex's.
  Meanwhile orc thieves (~5 cp) walked the isle, skipped because they pay no experience.
  `coin_short()` is true when fewer than 2 return scrolls are carried and purse + bank is
  under a scroll trip (fare + `SHOP_RESERVE` + 4 x 23 cp). While true, `prey_ok` lets mobs
  beaten often (3+ wins, no deaths, at most 1 flee in 5) through the no-experience test. The
  alignment guards still apply.
  **Docking needs a stir; place ourselves on landing (11-19, `dodbot.py.pre-docklook`).**
  - The ship docks only once the passenger does something ("The brow sentry wakes you"),
    about 10 s after the first command following the wait. Waits of 120, 300 and 600 s
    docked at 2:10, 5:10 and 10:15. `try_voyage` now waits 130 s, then sends `look`
    until it docks (up to 2 minutes).
  - `try_voyage` then calls `localize()` before returning. With `self.room` unknown on
    landing, `gear_trip` found no path to Blackmoor's armourer, gave up, and walked home.
    That cost three fares (05:05, 05:47, 06:28) and bought nothing.
  - `gear_trip` won't sail while `coin_short()`. Return scrolls (the way out of the lower
    sewers) come first; the gear trip's 173 cp threshold kept the purse from ever reaching
    a scroll trip's 242.
  **Provisions before the drop (11-19, `dodbot.py.pre-provision`).** The lower sewers have
  no food or water. Twice (07:02, 07:56) hunger about 15 minutes in sent it up on a 23 cp
  scroll, with lizardmen (~50k each at L24) still about. Before "patrolling below the drop",
  `provision_below()` checks that it carries 2+ foods (pack or bag) and ate and drank in the
  last 10 minutes. If not, it walks to a room with food and water within 40 steps (Hilorex's
  #1716, 36 steps from the sewers), fills up and asks Hilorex for food to carry. It tries at
  most once every 15 minutes, so a failure can't loop. The grind's other way down ("taking a
  one-way drop to reach prey") runs the same check (`dodbot.py.pre-provision2`).
  **Unknown alignment pull judged by the same mob (11-19, `dodbot.py.pre-alignmargin`).** At
  09:13 a rat ghost took alignment from 87 to 233. Then "a long snake arrives from the west",
  a room line never killed before, so its pull was unknown, took it to 416: race trouble,
  mental state ~-100. Another line of the same mob ("... from the south") had already shown
  it raises alignment by about 140. Now:
  - `prey_ok` borrows the pull and rise from another line with the same `mob_name`.
  - Above `align_soft` (150), a mob whose pull is still unknown isn't attacked unless it
    attacks first (at the 1000 cap untried mobs are still allowed).
  - No extra margin on `align_max`: wraiths land at about 226, but the trouble starts
    nearer 261.
  - `gear_trip` sails only when the purse covers the fare, the cheapest wanted item, and
    `SHOP_RESERVE`. At L24 the visor and bastard sword opened up, and it sailed with
    90 cp, landing with 40, too little to buy anything (purchases keep 100 back).
  **Finishing what joined in (11-19, `dodbot.py.pre-addfight`).** At #9726 a drow (~78k xp)
  hit for up to 86 a round and died with the bot at 137/370. A small drow that had joined
  in, and had landed nothing, was still fighting. 37% was under the 40% flee line and
  2.5× the drow's worst round, so it fled, losing 54k xp (and flees cost favor). Now, once
  the mob we attacked is dead (`last_dead_name` matches its room line) and something else
  still fights, `fight_loop` restarts the worst-round count for the newcomer. It stays while
  hp is above 25% and above 3× the newcomer's own worst round. This doesn't apply in
  good-prey rooms, where a joining defender still means leaving.
  **Rested before recently reopened rooms (11-20, `dodbot.py.pre-hpgate`).** L26 reopened
  the rooms quarantined until L25. Within 80 minutes it walked into the Pack's burrows in
  Myrlith Plains (#4566–#4567, shut since the flees and death of 11-08) at 273/390 hp.
  Kadishar, the pack leader, attacks on sight. It won at 79 hp, for 0 xp, and the pack rats
  pay 0 too. Now `walk` won't step into a room whose `danger_level` is within two levels of
  ours (reopened at this level or the last) below 90% hp; it rests first and then replans.
  Urgent trips (`goto`: food, water, healing, shopping, practice) are exempt.
  **Killers that maul in seconds stay shut longer (11-20, `dodbot.py.pre-mauled`).** At L26
  the hand-set `avoid_ranges` closed "until L25" all reopened at once, and in two hours:
  - The Pack: Kadishar ambushed it, 79 hp left, 0 xp.
  - The Vanisias Vengeance crew took it from 390 to 44 hp in 6 s, with three flees (58.5k xp
    each) and a recall supplication.
  - Draywin's gnoll fighter did 249 of 384 hp in one round at #7090, where it had also died
    at L19. It died: favor loved → honored (2500 → 1751, with the supplications), ~120k xp.
  - An Orc Holdings ogre took 181 hp for 257 xp, then a flee at #3109.

  Fixes:
  - In config.json those ranges now run through L28–L31 (backup `config.json.pre-mauled`):
    the Pack and the queen's rooms to 30, the ship and Draywin to 32, Perawindale and the
    ogre rooms to 29, the Valley of the Rose to 30.
  - New `mauled()`: the prompt that starts a fight records hp (`combat_began`). A death
    within 30 s that cost 40%+ of max hp shuts the room and 5 steps around until level +
    `MAULED_SLACK` (6), not + 2.
  - A flee within 15 s of such a mauling (any attacker, chosen or not) shuts 4 steps around
    until level + 4, not + 1.
  **Pit escape reads only a flying scroll (11-20, `dodbot.py.pre-flightscroll`).** In the
  sewer pit #90629 `take_flight` checked for "scroll" in the inventory, matched the scroll
  of return, skipped the search, and sent a bare `recite scroll`. That read the return
  scroll (23 cp) and teleported it to the Magical Room. Now only a scroll that isn't return
  or identify counts, a searched-up return scroll doesn't end the search, and with no such
  scroll it gives up rather than reciting.
  **Identify voyages only for something unknown (11-20, `dodbot.py.pre-idvoyage`).**
  `id_trip` sailed to Blackmoor (50 cp) whenever it was out of identify scrolls (20 cp),
  including right after every restart. Six voyages in four hours on 11-20, while return
  scrolls, the way out of the lower sewers, needed the same coins. Now the voyage needs
  `id_pending()`: a worn item, or a carried (Magical) one, missing from `item_ids`
  (scrolls, bags, potions and lights don't count). Walkable sellers are unchanged, and other
  Blackmoor trips (scroll, gear, light) still restock identify scrolls while there.
  **No "defender" flight in the sewers (11-20, `dodbot.py.pre-sewerdefender`).** While
  lowering alignment, a good-prey room's newcomer counts as a defender (#10552's older lady),
  and the bot leaves as soon as the child is dead. Lizardmen lower alignment, so 165 rooms,
  sewer rooms among them, are good-prey rooms. At 11:42 a muck monster joined a lizardman
  fight, and the bot fled at 204/398 hp the moment the lizardman died: 63k xp, and flees cost
  favor. Brave areas (`brave_areas`: Rock Tunnel Sewers) are no longer defender rooms, so the
  newcomer rule (25% hp, 3× its own worst round) applies there.
  **Fleeing the same place twice (11-20, `dodbot.py.pre-reflee`).** A flee from an attacker
  shuts the room and its neighbours for one level (`FLEE_SLACK`), but some places keep
  biting. A cave fisher in the dark Tunnels under Orborlon caused two flees at L25 (#1008,
  #1006, shut to L26), and the bot walked home from #10552 through #1001 just after
  reaching L27 and fled again at 155/398 hp (63k xp). Now, when the bot flees an attacker in
  a room that was already quarantined once, it gets the longer mauled closure
  (level + 4, 4 steps deep) instead. `config.json` also closes #1000–#1011 through L30.
  **Trips that can't reach the dock retry soon (11-20, `dodbot.py.pre-dockretry`).** The
  gear trip and the return-scroll voyage started their 30-minute timer before checking for a
  walk to the ferryman. Below the one-way sewer drop there's no such walk, and the bot spends
  most of its time there, so each attempt failed silently and waited another 30 minutes.
  After reaching L28 at 17:33 it went an hour without buying the L28 armour, and its last
  return scroll went at 18:10. Now `dock_reachable()` is checked first: from under the drop
  the trip looks again in two minutes. A walk to the dock that fails is logged ("voyage to
  …: didn't reach the dock").
  **No walking back past a fresh flee (11-20, `dodbot.py.pre-freshq`).** At 18:40, while
  exploring Arravale, a bristle boar at #21071 took the bot to 129/410 hp. After two failed
  attempts (22k xp each) it fled to the dead end #21072. `rest()` found no healer route at its
  level and retried with `QUARANTINE_SLACK`, which let the route through #21071 (just shut to
  L29). The boar attacked again, and a second flee cost another 68k. Rooms quarantined in the
  last 15 minutes are now remembered (`fresh_quarantine`), and the slack retry may not pass
  through them; the bot retreats or rests where it is instead. That same-fight quarantine also
  no longer counts as a repeat flee for the pre-reflee rule.
  **Closures that reopen too soon shut again (11-21, `dodbot.py.pre-reclose`).** Reaching L29
  expired two hand-set closures, and both killed it from full hp within seconds, an hour
  apart: the High Magus Tower checkpoint sentinels at #18074 (shut through L27 after a death
  at L19), and Scotia's grayknight at #30034, reached on Erian's airship (it had already killed
  the bot at L9, L13 and L21). Two corpse supplications took favor from loved down to honored,
  and it was praised by 06:29. Now a death inside any `avoid_ranges` or `auto_avoid` range that
  has run out adds an `auto_avoid` entry for the whole range until level + 12
  ("REOPENED TOO SOON" in the log). `config.json` was also extended by hand:
  - Scotia → L45, Magus Tower checkpoint → L41.
  - Perawindale and the ogre rooms (both open at L29) → L33.
  - The one-round killers due at L30 (Fields of the Jihad shade, Old Citadel mek, Valley of
    the Rose Vampyr Lord) → L34.
  **Favor band raised to honored–loved (11-21, `config.json.pre-favorband`).** By L29, large
  golems, muck monsters, slime-infested skeletons and "the blackest of the black shadows"
  roam the lower sewers. They join a lizardman fight at full hp and hit for 50–120 a round.
  - Four sewer flees, two deaths and a supplicate recall (a curse blocked the scroll at 84 hp)
    took favor from loved (2500) to favored (1372) in four hours.
  - With the old band (`favor_target` liked, `favor_floor` tolerated), farming would only have
    started below tolerated.
  - Now `favor_target` is "loved" and `favor_floor` is "honored". Below honored it farms
    favor: easy kills and sacrifices, no brave-area relaxation and no sewer-only patrol. It
    keeps farming until favor is back to loved.
  - Ranks run favored < praised < honored < cherished < loved (`FAVOR_RANKS`).
  **No braving or unsticking while farming favor (11-21, `dodbot.py.pre-favorstay`).** With
  nothing left to farm nearby, `grind()` fell through to the stuck branch at 08:39: "braving
  quarantined rooms", then `unstick()` walked 55 steps to an unverified exit in Orc Holdings.
  - There something blinded it and cursed it for 1078 ticks, and it fled at #3168.
  - The curse blocked its scrolls of return, so the next hunger trip ended in a supplicate
    recall. A flee and a supplication, both favor costs, mid-farm.
  - Now both are skipped while `favor_low()` is true. Then it rests and waits for respawns.
  **Leaving the sewers when they stop paying (11-23, `dodbot.py.pre-bravedry`).** At L29 the
  sewer lizardmen, rat ghosts and wraiths fell to 0–2k xp and orc thieves hit the kill cap.
  - The brave-area patrol in `grind()` always returned, resting when every room was fresh,
    so the voyage below it was never tried. From 06:00 on 11-22 to 22:30 on 11-23 it rested
    ~1,350 times for ~11k xp.
  - Now `brave_dry()` marks the brave areas dry after 2 hours (`BRAVE_DRY_GAP`) with no kill
    there worth 3,000 xp (`BRAVE_PAID_XP`, logged as `brave_paid_at`). For 6 hours
    (`BRAVE_DRY_REST`) it skips the sewer patrol and the sewer rooms in the generic patrol, and
    reads a scroll out if it's below the drop. After that the sewers get a fresh 2 hours.
  - While dry, `try_voyage()` counts a destination as worth sailing to when at least 20
    rooms reachable from it haven't been seen for 3 hours. At most one such voyage every
    2 hours (`dry_voyage_at`), so a recall home can't turn into a ferry loop.
  - On 11-21 High Magus Tower's kitchen (servants and a cook, 11–13k each) and a traveling
    merchant (48k) paid well in a single Blackmoor visit.
  - The dry voyage is now off (`DRY_VOYAGE = False`, `dodbot.py.pre-lightfirst`). Blackmoor
    joins the isle on foot (#16835 west → #1716), so after each landing the grind walked
    straight home to the isle's 0-xp orc thieves. Two voyages (22:42 on 11-23 and 00:42 on
    11-24) cost 100 cp for nothing. The dry flag itself stays.
  **The light before targets (11-24, `dodbot.py.pre-lightfirst`).** At 02:06 a light trip
  landed in Blackmoor, and `target_trip()` walked the bot 50 steps home to Yigos's locked
  door. The light trip then paid a second 50 cp voyage for a 3 cp lantern. Now
  `target_trip()` waits while the light slot is empty.
  **Stunned is not a win (11-24, `dodbot.py.pre-stun`).** At #3141 (Orc Holdings) a drunken
  orcish smith "smashes into you, leaving you stunned!". While the bot was stunned the prompt
  dropped the foe's condition, so `fight_loop()` logged a win ("I see no corpse here").
  - The main loop then lay down to rest at 53 hp beside the smith. It woke at 9 hp, fled
    (-54k xp) and used a supplicate recall. Favor went loved → cherished for 28 minutes.
  - Now a stun message (`STUN_RE`) keeps `fighting` true for `STUN_HOLD` (12 s) though the
    prompt shows tnl.
  - A "win" after a stun with no death message sets `last_attacked`, so the low-hp branch
    retreats or prays rather than resting in place.
  - config `avoid_ranges` now closes Orc Holdings (3100–3198) until L35, because it pays 0
    xp at L29. On 11-21 it blinded and cursed the bot, which ended in a flee and a supplicate
    recall. On 11-24 its orc kills swung alignment from ~0 to ~450 three times, bringing on
    race trouble (hitroll 12 → 2), before the smith. (`config.json.pre-stun`)
  **Tunnels under Orborlon reopened at L29 (11-24, `config.json.pre-orborlon`,
  `map.json.pre-orborlon`).** At L29 every mob the bot could reach paid 0 xp, and it sat at
  421,839 tnl for a day. The tunnels' cave fisher, behir, huge spider and crystal creatures
  have never been killed. Gangien chose to reopen the tunnels early rather than fight the
  sewer wanderers more.
  - config `avoid_ranges` #1000–#1011 now runs through L28 instead of L31.
  - `apply_avoid()` only ever raises a room's closure, so the map's stored `danger_level`
    and `avoid_until` for those 12 rooms were lowered from 31 to 28 by hand, with the bot
    stopped.
  - The usual safety nets still apply. A flee there shuts the room again for longer, since
    it was quarantined before. A death shuts the whole range for 12 levels ("REOPENED TOO
    SOON"). Favor below target stops the hunting.
  - The bot has a lantern for the dark, with 20 spares in the bag.
  **Shut again, and what the death showed (11-24, `dodbot.py.pre-lightout`,
  `config.json.pre-lightout`).** Ten minutes after the reopening, the bot killed a trapper
  in the dark at #1051. That kill paid 85k xp and took it to L30, but left it at 124/430 hp.
  The 24-step walk to a healer room went west into #1050, where the cave fisher waited. The
  bot fled at 93 hp, the fisher followed, and a giant cave rat finished it. The corpse was
  supplicated back with all its gear, but favor fell from loved (2500) to honored (1900).
  - config #1000–#1011 is shut through L35. The cave fisher has now caused flees at L25,
    L27 and L30 and a death.
  - **A light that goes out is replaced at once.** "a lantern goes out." went unnoticed on
    the ship, and the bot walked into the pitch-black tunnels with 14 spares in the bag.
    Now `LIGHT_OUT_RE` sets `light_out`. `walk()` stops at the next step, and `step()`
    re-reads the equipment and calls `light_trip()`, which takes a spare from the bag
    first.
  - **Deaths record the right room.** `_scan_events()` raises `Died` before `read()`
    reaches its `death_vnum` code, so that earlier fix never ran and the death went down as
    #None. Now the room is taken in `_scan_events()` itself: the last prompt before the
    death text, or else `last_vnum`.
  - **A scroll beats a long, hurt walk.** In `rest()`, below 35% hp, a path of more than 8
    steps to a healer or safe room that crosses any room shut before
    (`danger_level` > 0) reads a scroll of return instead.
  **Mainland stays (11-27, `dodbot.py.pre-mainland`, `state.json.pre-mainland`).** At L30
  the home side (everything walkable from #1730: Hilorex's isle and the sewers, ~860
  rooms) had nothing left to pay. 267 kills in 27 hours paid 8,285 xp in total, and it sat at
  ~2.53M tnl from 11-24 to 11-27. The mainland past Blackmoor (~1,180 rooms: High Magus
  Tower, Arravale, Mistwood, the Garden, Shadow Wood...) still holds most of the paying kinds.
  On the first stay the tower clerk, familiar lion, guard, cook, servants and bathing woman
  paid 6–18k each, about 500k xp in 13 minutes.
  - `mainland_trip()` (in `grind()`, after the light trip) sails to Blackmoor when no kill
    anywhere has paid `BRAVE_PAID_XP` (3k) for `HOME_DRY_GAP` (2 h, state `paid_at`). It also
    sails straight back if a restart or recall cut a paying stay short.
  - `update_fence()` (each `step()`) starts a stay on landing and sets `WorldMap.fence` to the
    mainland's rooms, so no walk leads home over the one-way #16835 west → #1716. Before
    this, every landing (light, scroll trips) walked straight home to 0-xp orc thieves.
  - A stay ends after `MAINLAND_GAP` (75 min) with no 3k kill on the mainland (state
    `mainland_paid_at`), after `MAINLAND_MAX` (8 h), or when favor falls below the floor.
    Then the fence lifts, it walks home, and the mainland waits `MAINLAND_REST` (3 h).
  - `try_voyage()` does nothing during a stay: the fence hid the walk home, so the isle
    looked worth a 50 cp fare.
  - The home side is found from `HOME_ROOM` (#1730), not `recall_room`. At 23:28 it
    explored the Garden's unmapped west exit (#5512) into the Fields of the Jihad (#5631,
    shut through L34). A scroll there failed ("For some strange reason... nothing happens"),
    and `recite_return()` still made #5631 the recall point, so every room counted as home
    side and the stay ended. A recite that says "nothing happens" no longer moves
    `recall_room`, and "strange reason" marks the room no-recall. state `recall_room` was
    reset to 1730 by hand.
  - Alignment falls fast on the mainland (−3 → −895 in 15 kills; the tower folk are good).
    Aer'isalia's favor stayed at 2500 (loved) through it. Watch favor; the favor floor ends a stay.
  **Safer stays (11-28, `dodbot.py.pre-staysafe`).** The second stay lost ~187k xp and
  ~420 favor (loved → cherished). Something in Shadow Wood (#4617) took it from 430 to 162 hp,
  and it fled three times. Later a drow pack in the Undiscovered Sanctuary (#9768) took it to
  88 hp. It rested where it stood (no haven inside the fence), was attacked asleep, fled
  three more times, and prayed out with a scroll of return in the pack.
  - "Hunted while nearly dead" now reads a scroll of return before praying (everywhere,
    not only on stays).
  - In `rest()`, below 40% hp on a stay with no healer or safe room reachable inside the
    fence, it reads a scroll home. The stay resumes by ship once it's healed.
  - `MAINLAND_FLEES` (3) flees in one stay end it, with the usual `MAINLAND_REST`.
  - The "sealed in" scroll in `grind()` is skipped during a stay: the fence hid the
    trainer, and at 00:24 that read a scroll home from Shadow Wood.
  - Known: a gear swap (by the MUD's `compare`, AC-based) took a pair of black thongs
    (+10 mv) over soft leather boots (+100 mv), so max mv fell from 515 to 425.
  **No unsticking into the Jihad (11-28, `dodbot.py.pre-nounstick`).** Death 66 at 00:47.
  On a stay with mv 161/425, the patrol was skipped (it needs half movement), so `grind()`
  fell through to `unstick()`. That checked the assumed east exit of "A Grassy Knoll" #5512
  (Garden), whose look-alike #5656 lies in the Fields of the Jihad (shut through L34). The
  shade killed it; the corpse was supplicated back (favor cherished → praised, farmed back
  to loved by 01:15), and about 300k xp was lost.
  - `unstick()` no longer checks unverified exits in a room with any exit into a room at or
    above our level (danger or `avoid_until`).
  - In `grind()`, when stale rooms exist but movement is under half, or during a stay with
    nothing in reach, it rests ("nothing to hunt ... resting") instead of braving or unsticking.
  - Also seen: flees at #4617 quarantined Shadow Wood's #4616–4620 to L34, which cut
    #4639 off from all food, and a scroll out ("no food or water known") was right.
  **Gear by identify, not just `compare` (11-28, `dodbot.py.pre-gearscore`).** The MUD's
  `compare` goes by armour class alone. On 11-27 it swapped soft leather boots (+100 mv) for
  black thongs (+10 mv). On 11-28 it swapped the Staff of the Wanderer (+25 mv, −10 ac) for
  a +1 wisdom stone, then dropped and sacrificed the staff. Max mv went 515 → 400.
  - `worn_count()` now records `worn_by_slot`. For a non-weapon, `id_verdict()` returns
    "worse" when every item in that slot is identified and none scores lower by
    `gear_score()`: armour class, hit/dam roll and stats, then hp and moves. Staff 9.75 vs
    stone 0.5; boots 16.8 vs thongs 7.3.
  - The staff drops from nomadic wanderers (#3915–3920 on the home side, 8 drops so far),
    so autoloot can bring it back.
  - Crow Marsh (#21082–21088): 6 flees at 78k xp each on 11-28 (a crow, then attacks while
    resting there; scrolls fail there). Flee quarantines shut it through L31 only. A config
    closure through L36 is proposed but not applied (needs Gangien's OK).
  **Stays keep to rooms with a way back, and go where kills paid (11-28,
  `dodbot.py.pre-returnable`).** The 05:45 stay earned 0 xp. The patrol took the nearest
  stale rooms (Arravale, the Southern Plains, Shadow Wood) and never got to High Magus
  Tower (unseen for 7 hours, 6–18k a kill). Then it walked into a Shadow Wood pocket
  (#4606–4609) whose way out flee quarantines had shut (#4616–4620 to L34), and read a
  scroll out for water at 06:07.
  - `returnable()` walks backwards from `MAINLAND_ANCHOR` (#16928, Blackmoor's fountain)
    over passable rooms and unblocked exits at our level. The stay's fence is the mainland
    rooms in that set: 476 of 1,182 at L30. If the bot is already outside it, the whole
    mainland is allowed so it can walk out.
  - Each 3k+ kill records its area in state `paid_areas`. During a stay the patrol tries
    those areas first, most recent first (seeded with High Magus Tower), before
    `hunt_areas` and the nearest stale room.
  **The fence only holds walks that start inside it (11-28, `dodbot.py.pre-fencestart`).**
  Favor fell from 2500 to 1387 (favored, under the floor) in this window, all from prayers:
  - 07:03: it attacked Sarit at #21010 (Arravale) at 341 hp and fled at 43. The scroll
    failed in #21012 (no-recall), so it prayed (loved → cherished, farmed back by 07:46).
  - 08:05: a hunger scroll took it home mid-`step()`. `update_fence()` only runs at the top
    of `step()`, so the stay's fence still hid Hilorex's food. It read two more scrolls (one
    at the recall point: "Nothing seems to happen") and prayed twice: 2287 → 1387. It
    then looped in `rest()` at #1730 for half an hour, with the stay never cleared.
  - Now `path_to()` ignores the fence when the walk starts outside it.
  - `recite_return()` in a no-recall room whose step out is refused (#21010 shut beside
    #21012) used to retry four times a second for 10 minutes. Now it gives up on scrolls
    there for 10 minutes ("still in no-recall").
  - The stays paid well regardless: 2,664,702 → 1,834,448 tnl (~830k) from 06:43 to 08:38.
  **No cooldown after a favor pause (11-28, `dodbot.py.pre-favorrest`).** A stay ended for
  low favor at 08:43. Favor was back to loved by 09:04, but the 3-hour `MAINLAND_REST` kept
  it at home (0 xp) until 11:43. A "favor low" ending no longer sets `stay_ended`;
  `mainland_trip()` already waits while favor is low. state `stay_ended` was cleared by hand.
  **Quicker rounds where it pays (11-28, `dodbot.py.pre-paidgap`).** From 10:38 to 12:37 the
  stays paid ~1.1M xp (1,834,448 → 721,344 tnl) with no flees or prayers. Between rounds
  the bot rested "nothing to hunt" for up to half an hour, while the tower clerk was back
  every 7–8 minutes. During a stay, rooms in areas that paid in the last 2 hours
  (`paid_areas`) are now patrolled again after `PAID_PATROL_GAP` (8 min) instead of
  `PATROL_GAP` (30 min).

**Short rest after a full stay (11-28, `dodbot.py.pre-maxrest`).** A stay that ends only
  because its 8 hours are up was still paying, so the mainland now waits 20 minutes after it
  (`MAINLAND_MAX_REST`) instead of the 3-hour `MAINLAND_REST`, which still follows flee and
  dry endings. `state.json` keeps the reason in `stay_end_why`.

**Old shuts don't force a scroll (11-28, `dodbot.py.pre-oldshut`).** `rest()` reads a scroll
  instead of a long healer walk past a shut room, but it counted any `danger_level`, so the
  tower's #18001 (shut to L24) sent the L32 bot home 20 steps from a healer at 17:32. Only
  rooms shut to within `QUARANTINE_SLACK` of our level count now.

**Closures reopen two levels late (11-28, `dodbot.py.pre-reopen`).** At 21:19, minutes after
  L33, the bot landed at Blackmoor, walked aboard Vanisias Vengeance (avoid range through L32)
  and was killed from 434 hp (death 67, favor 2500 -> 2102). A level adds only ~6 hp, so
  `apply_avoid()` now keeps every config/auto avoid range shut `REOPEN_MARGIN` (2) levels past
  its `until_level`. Draywin, Tamwich camp and the ogre football rooms, which had also
  reopened at L33, shut again until L34–35.

**Combat skills (11-29, `dodbot.py.pre-skills`).** At L33 the bot had 49 unspent practices,
  wielded a quill pen (a short blade) with short blades at 0% (-5 to hit), and had never
  practiced critical strike, pummel or frenzy. A trainer only takes a skill to 17% (20% of the
  warrior adept) and a 0% skill never grows by use, so `handle_practice()` now practices the
  wielded weapon's skill first, then `COMBAT_SKILLS`, each until the trainer's cap. In a fight
  `combat_skill()` picks pummel (min(level, 40)) or kick (1..level) by expected damage, giving
  pummel a third of the rounds while it trains; `warcry()` uses frenzy before a fight about
  every 20 minutes. `refresh_skills()` re-reads the list every 30 minutes.
  At startup the equipment isn't read before practice, so `handle_practice()` reads it first
  (on 11-29 the first run skipped short blades). One session took each 0% skill to the 17% cap.

**Wait at home, don't patrol (11-29, `dodbot.py.pre-shortwait`).** During the 20-minute wait
  after an 8-hour stay the home patrol walked into the Rock Tunnel pit (#90606), missed the
  sailing and read two scrolls: 50 minutes lost. `grind()` now sleeps through that wait.

**One-round killers wait for hit points (11-29, `dodbot.py.pre-onehit`).** With the 2-level
  margin Draywin (kobold and gnoll fighters, 215-249 hp in one round, deaths at L19 and L26)
  would reopen at L35 with 476 max hp. `apply_avoid()` keeps the biggest "N hp in one round"
  in an avoid range's note as `avoid_hit`, and `hold_one_round_killers()` holds those rooms
  shut a level at a time while max hp is under `HIT_MARGIN` (2.5) times it: Draywin, the
  Fields of the Jihad, Old Citadel and Valley of the Rose for now.

**Every skill practiced; warmup (11-29, `dodbot.py.pre-allskills`).** After the weapon skill
  and `COMBAT_SKILLS`, `handle_practice()` now gives every other listed skill (but the tongues
  in `NO_PRACTICE`) its session: one reaches the 17% cap, and a 0% skill never grows by use.
  `warcry()` also casts warmup (+level hp, +1 dex for level*10 ticks) before a fight, again
  after "Your muscles have cooled down"; frenzy is renewed on "You begin to calm down".

**Alignment-barred gear, stuck robes (11-29, `dodbot.py.pre-antialign`, `.pre-dropkw`).**
  `align_barred()` reads anti-evil/-neutral/-good from identify: such weapons are no longer
  hunted (12 re-plans for the anti-evil tower sword in 6 minutes) or kept. "drop meditation"
  never found the robes of meditation, which held one of the five slots for 9 hours: the
  full-inventory drop now tries keyword guesses (`use_item`), and `item_kw(s)` skip the
  "(Magical)" flag (a "drop magical" could hit the bag of holding).

**Sent commands reach the transcript (11-29).** `session.log` used to be flushed only when the server sent text, so when tdod.org went quiet before dropping the link, the bot's last ~17 minutes of commands never reached the file and it looked stuck. `send()` now flushes too.

**Offline time isn't stay time; plural keywords (11-30).** The 27-hour server outage from 11-29 12:07 ended a paying tower stay as "no kill in 75 min" the moment the bot logged back in, which cost a 3-hour cooldown. `update_fence` now saves `fence_checked` and moves the stay clocks on by any gap over 10 minutes. "robes of meditation" are keyworded `robe mage`, so no keyword guess matched them. `item_kws` now also tries words without a trailing s, and `use_item` drops a cached keyword the game says it doesn't know.

**Blind isn't blocked or desperate (11-30).** A tower guard's blindness made the food 32 steps away look unreachable, and it shut #18040 west until the next level. The scroll couldn't be read blind, so the bot prayed (loved -> cherished). Now `block()` ignores "can't see a thing" and clears old blocks of that kind at startup. `desperate()` is false while blind, and a shop meal is up to six items, not two. The offline shift of the stay clocks now applies only across a login.

**Shadow Wood Forest shut (11-30).** Death 68 came at #4618. A megalo-centipede fight drew in an elven mage (fireball) and an elven warrior (two "decimates"), and the bot fell 348 -> -5 in one round. #4600-4640 had no config range, only an automatic shut on #4600, so the patrol walked through #4616 -> #4618. The config now shuts it through L40 (L42 with the margin), noting 353 hp in one round.

**Trapdoors, torches, open stays (11-30).** The Garden's grassy knoll #5512 ("winds of change") drops you at #5656 in the closed Fields of the Jihad. The bot prayed its way out (loved -> cherished). The config now shuts #5512 through L40. `mark_trapdoor()` closes any room whose step lands us in a closed room. A torch worn over the Eye of Hilorex made the "keep swapping" rule sacrifice the eye. Now `BURNABLE_LIGHT` never displaces a lasting light. A held torch sends the bot to the newbie chest, which restocks the eye: it fetched it plus gauntlets, a belt and the Visor. `mainland_trip` waits while a stay is still open, since a voyage then has no path to the ship.

**Stays judged by xp earned, not kill messages (12-01).** At L36 the Matriarch's kill message fell to ~500-1400 xp for repeat kills, while damage xp kept the tower paying ~350k an hour. The 3000-xp kill test ended a paying stay as dry (06:46) and set a 3-hour cooldown. A stay is now "paying" while the prompt's tnl falls by `STAY_PAY_XP` (30k) within `MAINLAND_GAP`, or a level is gained.

**Fights mark areas paid by xp earned (12-01).** Most xp is damage xp, and fights a mob starts never reached the kill-message test. Arravale's bristle boar (#21071) paid 78-128k a fight but Arravale stayed off `paid_areas`, so it was patrolled every 30 min instead of 8. Now a fight whose tnl drop is 3k+ marks its area paid (`fight_paid`, logged as "fight paid N xp in AREA").

**Bank loop (12-01).** With 745 cp carried and 588 held for Mistwood's L37 gear, `bank_trip` walked to Blackmoor's bank, deposited nothing and returned True, every tick, from 15:12 to 16:38. The stay ended dry. It now counts the gear money before going, and a visit that deposits nothing backs off 10 minutes and lets the tick go on.

**Crow Marsh is a shuffled maze (12-01).** Arravale #21083-21087 are no-recall, and every area reset re-randomizes their exits (`R 0 2108x 4` in arva.are). Opened at L37, the bot got lost there, went hungry, and a supplicate recall cost favor (loved -> cherished). Config shuts them for good.

**All the attacks, and gear bought again (12-01).** `combat_skill` tries disarm once a fight. While hp is 70%+, half its skill rounds train the least-learned of TRAIN_ATTACKS (blitz, headbutt, lunge, roundhouse, uppercut, elbow, punt, shoulder, jab, punch, bash): they sat at the trainer's 17%, and a skill grown to adept pays 1000 x its level in xp. Uses are counted in state `skill_uses`. `gear_todo` buys an item again when its slot is empty (6 h apart), and gear_buy adds Blackmoor's diamond ring (second finger) and girdle of fire giant strength (waist).

**Kill cap and stay rest (12-01).** DoD's kill list (add_kill: (level+3)*25/50 kinds, 20 at L37) cuts xp, damage xp included, by (20-n)/20, halved past 10 and zero at 20. The boar fell from 128k to 5-9k a fight by x18. Rotation now starts at 11 kills. A stay that ends dry with capped earners records `stay_end_capped`, and the home rest ends (20 min minimum, no HOME_DRY_GAP) once home kills have pushed them off the list.

**Capped stays end sooner (12-02).** With fresh kill counts, a stay paid ~1.07M in 2 h (boar 171k, 163k, 118k...). Once an earner reaches 11 kills, the stay ends after 30 min under STAY_PAY_XP (CAPPED_GAP), not 75. At 13 kills (CAPPED_KILLS) it ends at once: at x13-16 the boar's 15-34k fights kept clearing 30k every 20 min, ~250k/h against ~500k/h for a fresh list. Home kills reset the list, and the bot sails back after 20 min.

**No diamond rings; no sailing while capped (12-02).** Blackmoor's diamond ring is a 'treasure' with no stats, and a boar fight scrapped one. It's off gear_buy (the girdle, +5 str, stays). mainland_trip won't sail while an earner is at CAPPED_KILLS: an 'hours up' ending rests only 20 min, and would have sailed back with the boar still capped.

**Gear trips to shops nobody can reach (12-02).** Mistwood (the L37 elven gear) is only reachable through Shadow Wood #4614 (shut to L40). So every gear trip paid the fare to Blackmoor, found no way, and walked home. gear_trip now sails only if Blackmoor's fountain has a path to a seller.

**Mob-started earners and home rotation (12-02).** `best_xp` was set only by fights we started, so the boar (it always attacks first) never counted as an earner for rotation_wanted or the kill-cap endings. fight_paid now records each fight's tnl gain under the dead kind's name (`dead_kind`, from _scan_events). While rotating at home, `pays_nothing` skips kinds already on the list that never paid 3k: orc thieves x11 and rats for two hours had moved the boar only from 10th to 17th of 20. After the fix it went off the list in 40 s.

**Short patrol gap by room (12-02).** The 8-minute recheck (PAID_PATROL_GAP) went to whole areas that paid. Arravale's 100+ rooms then kept the bot circling Arravale and the tower (moves spent, then rests) while only the boar's rooms paid, and the Sanctuary went unseen for 3 h. Now it goes to rooms where a fight paid 3k+ (`paid_rooms`, kept 2 h) and rooms within 2 steps of them.

**Spare potions go in the bag (12-02).** Two potions of evolving, the bag, a scroll and food filled all 5 carry slots, so corpse coins were left behind ("can't carry that many items"). `stow()` now bags every potion past the first, and the coin retry may bag one too.

**Interrupted stays sail straight back (12-03).** An 11-hour server outage (12-02 20:20 to 12-03 07:50) shifted the last stay's `stay_ended` forward with the stay clocks, and the login at home sat out a 3-hour MAINLAND_REST from it. An interruption now clears `stay_ended` and restarts `mainland_paid_at`, so `mainland_trip` sails at once.

**Kill cap 9 (12-03).** At L39 the bristle boar is nearly the only mainland earner and pays v*(20-n)/20, halved from its 11th kill. Boar fights come every ~11 min and a home rotation costs ~25 min, so a stay now ends at 9 kills (`CAPPED_KILLS`, also the default for `rotation_wanted`): about 15% more xp per hour than ending at 13. The game's kill list is first in, first out (handler.c add_kill): a kind drops off after 21 new kinds at L39, however often it's killed again. On 12-03 mainland kills pushed the boar off at x11 with no trip home. So `capped_far()` ends the stay at 9 only when the boar is more than `ROTATE_NEAR` (5) places from the end of the list, and at `HARD_CAP` (13) kills whatever its place.

**Rooms that hurt (12-04, death 69).** The Garden's Crumbled Shrine (#5527) has a room `rand_prog 50` that casts necro on a random person: 552 -> 32 hp. The bot then slept there ("resting where we are") and died, losing ~1.19M xp, with favor loved -> honored. #5527 is shut in config through L99. A drop of 30%+ of max hp with no fight on now marks `hurt_room`, and the low-hp rest first steps out of that room (or reads a scroll). A scan of every area file's timed room progs found no other mapped room that does more than 25 damage.

**Rotation on the mainland (12-04).** After a kill-cap ending the bot rotates kinds wherever it is, and the mainland has plenty of them (tower folk, drows, animals). On 12-04 the rotation finished there, and then the bot sailed home and straight back, about 12 minutes lost. `mainland_rest()` is now 0 once a capped stay's rotation is done, so the next stay starts on the spot. The rotation can also finish partway through a decision cycle, before `update_fence` sees it, and the next step was an explore voyage home (08:23 on 12-04). That step now starts the stay first.

**Rotation kills during respawn waits (12-04).** Once a kind that paid 3k+ this stay is on the kill list, the 0-xp mainland kinds (tower folk, elephant, merchant) are hunted during the boar's respawn waits instead of all after the kill cap: each new kind pushes the boar a place down the list either way, and their healer rests now fall in idle time. The 21:56 rotation on 12-04 (tower folk, two healer rests, home) took 33 min.

**A blamed death no longer bars weak mobs for good (12-05).** kill_level added +2 levels over a mob's stats["level"] for any death, but that field is the level of the last fight, so one death (often misblamed: room progs, blindness) barred the mob forever. A mob rated con -4 or less and beaten 5 times per death is now exempt. This freed the newbie student and the untamed horse in Arravale: with them the mainland has enough kinds (22+) to push the boar off the 21-slot kill list during respawn waits, with no trip home.

**Dell's inn is shut for good (12-05).** Death 70 (07:57, #21010 Public Room): Sarit the waitress fought it and Peace Master Tamon (L40, ~1900 hp, sanctuary, fireshield, dispel evil) joined; at alignment -1000 one round took 258 -> 47 hp. Tamon sits in the Office of Peace (#21008) and walks to the inn for breakfast (time_prog 6). config avoid_ranges shut #21008 and #21010-21027 until L99, and Sarit is in avoid_mobs (an earlier Sarit fight at 07:25 had already gone 608 -> 129).

**Gear mobs matched by name start; earners by recent pay (12-05).** After death 70 lost the quill pen (Tamon disarmed it), the weapon grind hunted "a drow" for a small crystal dagger, but matched any line containing "drow", so it fought small drows (0 xp, 100-180 hp a fight, six healer rests in an hour). is_mob_line() now wants the line to start with the kill name (after "(...)" tags); article-less names still match as whole words. Their x9 count also ended the stay at the kill cap after three boar fights, because rotation_wanted/capped_far took lifetime best_xp (small drow: 27k at L30) as proof of an earner. earner() now wants a 3k+ fight in the last 24 hours (earned_at), falling back to best_xp only for kinds not marked 0-xp at our level.

**Dell's village girls hunt (12-05).** The blond and dark-haired girls (#21020/21021, L30, ~900 hp, day only) dodge and parry almost everything. On 12-05 one beat the bot to 194 hp, then tracked it down twice ("Alas, we meet again"): three flees at 140k xp each. They are in avoid_mobs, and after any flee on a mainland stay that leaves hp under 45% the bot reads a scroll home instead of resting nearby.

**Weapon upgrades swap the wielded weapon (12-05).** With a weapon wielded and a shield held, `wear <weapon>` answers "You cannot dual wield while holding a shield!", and the bot dropped and sacrificed every quill pen the tower clerk gave it, though `compare` rated it above the gleaming longsword. That answer is now handled like a full slot: remove the worse weapon, wear the new one, and put the old one back if it fails.

**Weapon skill counts in weapon_score (12-06).** fight.c gives (learned−50)/10 to hit and a quarter of that to damage for the weapon's skill. A war spear (piercing arms, 43%) displaced the quill pen (short blades, 95%) and the pen was dropped; weapon_score now adds that bonus, so the pen (21.5) beats the spear (19). A voyage that fails on a lagged step now retries in 2 minutes (up to three times) instead of 30.

**Past the boar: Shadow Wood reopened (12-07).** create_mobile gives each mob number_fuzzy(level), so the L32 boar spawns at L31–33, and xp_compute scales by (victim − us + 10)/10: at L41 that's 0/0.1/0.2 and at L42 only the L33 boar pays. The next earners (Mistwood's L33–38 citizens, bard, fisherman, atomie, guards; Shadow Wood's dryad and centaur; Orborlon's bowlers and huge spider) are all reached through Shadow Wood, shut to L43 since death 68. The elves only greet ("Welcome to our forest"); only the centipede and musk creeper are aggressive. A fix script opened Shadow Wood except #4617 (centipede), #4618 (elven warrior + mage) and #4629 (Tamwich captain, mage and soldier) (backup map.json.pre-swopen). Ratings from more than 10 levels ago that said "stronger" (con ≥ 0) and were never beaten 3 times are no longer trusted: such a mob isn't prey until `consider` rates it again, and recheck trips now include them (con 8–9 was excluded before). The first try failed: config avoid_ranges' 4600–4640 (until L40, + REOPEN_MARGIN 2) re-shut every room the bot entered, so the range is now only #4617–4618 and #4629 (until 99). Also `strong_bystander` counted a stale con ≥ 6 as a strong mob, ruling out every Mistwood room for recheck trips; stale ratings no longer count. Config `recheck_areas` (Shadow Wood, Mistwood, the Orborlon tunnels) come first on recheck trips, every 10 minutes while any remain. Second re-shut: the old range note's "353 hp in one round" had set `avoid_hit` on every Shadow Wood room, and `hold_one_round_killers` keeps such rooms shut while max hp < 2.5 × the hit; the fix script now clears it outside the three kept rooms.

**Low-level mobs with our hp are skipped (12-07).** do_consider's "looks about as strong as you" means 1–300 hp *more* than ours. "Very inexperienced but looks about as strong as you" scored −3 (easy), yet it marks a low-level mob built up with defences: Dell's girl (dodge, parry, kicks), Delryn (shockshield, 614 → 84 hp) and an apprentice magi (spells, 603 → 229). Consider ratings now keep their parts (`exp`, `str`), and a mob rated less experienced (≤ −2) with at least our hp (`str` ≥ 0) isn't picked as prey until beaten 3 times.

**Death 71 and Shadow Wood's neighbours (12-07).** Opening Shadow Wood also opened what borders it, and config avoid_ranges had them shut only to L32–35 though their #RANGES are far above: Becklineon Castle L50–80, Draywin L60–75, Old Citadel L75–100, Valley of the Rose L80–100, Aaralae L42–62, Empire of Elandra L88–100. At 12:08 the bot explored Becklineon to the throne room (#70150) and was mauled within seconds (favor loved → honored). All six are now shut until 99 (Elandra added). The same window the Orborlon tunnels paid: the cave fisher 143k and the trapper 170k a fight (the kill messages 29k and 44k).

**Ten kills, nothing to mend in the code (12-26).** 12:21–14:22: ten ninja leader kills (439k, 417k, 398k, 327k, 318k, 554k, 495k, 503k, 396k, 448k), one every 12.5 minutes, which is his reset; tnl 13.5M → 9.2M, 2.1M/h at L80. No flee, deaths 76, favor loved, about 23,800 cp (270 cp down in two hours; three repairs at Orun, 13:08 and 13:33). No refusal, no hold, no block, no "not setting out" in the window. The armour hunt still walks the Shadow Wood between fights for the empty finger, hold and waist slots and finds nothing; it costs no kills, the reset is the limit.

**Quiet again; one calming of the mind (12-26).** 10:22–12:21: nine ninja leader kills (564k, 500k, 467k, 482k, 363k, 285k, 454k, 597k, 371k), tnl 17.6M → 13.5M, 2.0M/h at L80. No flee, deaths 76, favor loved, about 24,000 cp. Nothing changed in the code. The 10:22 change showed at 11:36: "warmup: failed (cramps); again in a minute", done at 11:38. A heavy ring of iron came off Shargugh at 11:53 (finger); the waist slot is empty now (the pouch is gone). 11:53 → 12:16 took 23 minutes: at 11:55 score read "Your mind is racing" (~20), `tend_mind` filled up at the fountain and with food (mended in four minutes), and the fountain's thirst held the round back until four potions fitted (12:13). That is the fifth such calming in six days; left as it is.

**L80; a cramp that was a real one (12-26).** 08:21–10:21: L80 at 09:25, eight ninja leader kills (343k, 469k, 640k, 529k, the level, 380k, 369k, 386k), tnl 17.6M. No flee, deaths 76, favor loved, 24,100 cp (1,400 down, three repair visits among it). The level-up kill read "fight paid a level xp" this time, and no hold followed. The last three pays are his x7–x9 at 10/13 of the cap; our list has dropped him since, so the next should be fresh (469k–781k). Thirst came round at 09:25 (5 h 16 min after the last): fountain, and the usual wait to 09:45. One thing fixed (dodbot.py.pre-cramps; restart 10:22 in Ouranos):

  - **An hour without warmup.** 09:15: "Your muscles have cooled down", and the warmup that followed at once drew "cramps". Since 12-25 a cramp is read as "already on" and waits an hour for the wear-off line; this one was the skill failing (95%), with the affect just gone. Fights at 09:45, 09:57 and 10:11 began at 1241–1303 of a 1303 max where warmup makes it 1387 (none went under 857). Now the wear-off line sets `warm_off`, and a cramp while it is set tries again in a minute ("failed (cramps); again in a minute"); only a cramp with nothing known (after a restart) is taken as already on.
  - At L80 two expired blocks were tried again and refused properly ("blocked #10577 up", "#10563 up": "You are not ready to go down that path."), at once and for the right reason. No closed range opens at L80 (none has `avoid_until` 78–82).

**Steady; coin is the slow leak (12-26).** 06:23–08:21: eight ninja leader kills (414k, 435k, 492k, 523k, 593k, 464k, 508k, 465k), tnl 6.58M → 2.69M, 1.95M/h (his reset sets the pace: one kill per 12–16 minutes). No flee, deaths 76, favor loved. Nothing changed in the code. Coin: 25,500 cp, 1,080 down in the two hours (38 potions are 988 cp; a kill drops about 80). At 500 an hour the bank lasts two more days; he pays 10/13 of the cap at L80 and a thirteenth less each level after, so the earner will want changing before the coin does.

**Another quiet two hours, and a server restart (12-26).** 04:21–06:23: ten ninja leader kills (324k, 452k, 662k, 454k, 510k, 526k, 386k, 542k, 552k, 471k), tnl 11.66M → 6.58M, 2.5M/h. No flee, deaths 76, favor loved, 26,580 cp, 30 potions bought. Nothing changed in the code. The game closed the connection at 04:59:58 (refused twice, back in at 05:00:42, 44 s; the bot was resting in Ouranos). 04:29: "paid 323720, under its x4: the game still lists it, counting from 7", the pay check doing its job. 06:20–06:22: six `kill leader` looks before he was back ("fought in #27517 after 6 looks in"), 13 min 50 s after the last kill.

**A quiet two hours (12-26).** 02:21–04:21: nine ninja leader kills (568k, 460k, 469k, 423k, 420k, 549k, 663k, 393k, 400k; he stands at x4, eighth of twenty on the list), tnl 16.06M → 11.66M, 2.2M/h at L79. No flee, deaths 76, favor loved, 26,710 cp, 18 potions bought, three repair visits, all armour "good shape" or better; both finger slots are empty again. Nothing changed in the code. At 04:08 thirst came round (seven hours after the 21:01 fountain): a drink at the square, and the round waits until four potions fit again, to about 04:27 ("the stomach takes 1 more potions, 4 wanted"). The drink falls right after a fight, so it costs some eight minutes over the usual gap.

**L79; the level-up kill read as a negative pay (12-26).** 00:21–02:21: L79 at 00:54, seven ninja leader kills (561k, 615k, the level, 722k, 615k, 438k, 421k), tnl 16.06M. No flee, deaths 76, favor loved, alignment −1000, 27,160 cp. No exit was blocked and no round went short. One thing fixed (dodbot.py.pre-levelpay; restart 02:22 in Blackmoor):

  - **43 minutes without him after the level** (00:54 → 01:37). `fight_paid` takes the pay as tnl before minus tnl after unless the level changed; this time the prompt's new tnl was read before the level was, so the L79 kill came out as "paid -17768983". The round's pay check took that for a mob the game still listed ("counting from 10"), the hold stood ("x10 on the kill list: clearing it first"), a filler sweep ran, and at 01:11 the old kill-cap rule ended the stay with a scroll home. The bot's own list let him go at 01:23 and he paid 722k at 01:37.
  - Now a tnl that went up counts as a level gained (no figure, "fight paid a level"), and `note_line_kill` reads no evidence from a gain that is not positive.
  - At L79 he pays 11/13 of the cap (688k before the roll); 438k and 421k at 02:03 and 02:15 are the low end of x3–x4, or the game's count is ahead of ours again. The pay check will say so if it is.
  - The trip home was not all loss: a second orc's ring went on at 01:12.

**The bank door was shut by a passing thief (12-26).** 22:21–00:21: seven ninja leader kills to 23:42 (444k, 610k, 590k, 490k, 675k, 612k, 526k), then none for 47 minutes; tnl 6.35M → 1.90M. No flee, deaths 76, favor loved, about 27,100 cp. What happened, and what was changed (dodbot.py.pre-moveblock, map.json.pre-unblock; restarts 00:23, 00:27, 00:28; 561k from him at 00:30, tnl 1.34M):

  - **22:44, #16893 east (the bank's only door) blocked.** The `east` was answered late; what came first was "a thief arrives from the west." and "a stray dog growls at someone.  Better leave the room before the fighting starts." `MOVE_RESULT` ends the wait on the word "fighting", no branch of `move()` knew the text, and the last fallback blocked the exit with the chunk's first line as its reason. A block holds for five levels (`path_to`: level < its level + 5). The bot was in the bank a moment later, but `withdraw` and `bank_trip` path to it and found none, without a word in the log.
  - **No coin, no potions, no round.** The 300 cp in hand went on potions and a hat (23:31); the chainmail's repair was quoted and not paid twice (23:31, 23:43); the last potions were bought at 23:31, and from 23:52 the round read "not setting out: 3 of 6 'potion of healing' in hand". Boats and patrols went on (a ferry every 90 s).
  - `move()`: a block's reason is now the line that is a refusal (`MOVE_REFUSAL`: closed, locked, blocks your, need to fly, not ready to go, ...). An answer with none goes to the look-and-see branch, and text that is no known refusal blocks only at the third try from the same room. map.json: #16893 east and #16924 south ("a guard arrives from the north.", L76) unblocked by hand with the bot stopped.
  - **Up in Ouranos the shortage was invisible.** `shopping_trip` buys only what has run out when it starts from a `rest_here_areas` room (the climb back costs a scroll), and 3 potions is not none: after the bank was back (00:24: 387 cp withdrawn) it still bought nothing. A live round short of its `need` is now exempt, and a round that is short with nothing buyable says so ("shopping: a round is short ... but no shop on the map sells it for the N cp in hand").
  - **Three refusals was too few.** Six carrots at 00:16 read "You are full."; the hunger point that clears it comes on half the ticks, three probes in four minutes were refused, and the three-in-a-row rule of 20:25 put thirst at 48 (true count about 32): "the stomach takes 1 more potions, 4 wanted". Now refusals are laid to the meal for ten minutes from the first (state.json `food_since`) before the thirst count is doubted. state.json `thirst` set to 35 by hand. `full_after` has learned carrots (6) and walnuts (5).

**Two gorgets, one mended (12-25).** 20:21–22:21: eight ninja leader kills (508k, 594k, 658k, 529k, 493k, 476k, 455k, 764k), tnl 11.2M → 6.35M, 2.4M/h. No flee, deaths 76, favor loved, alignment −1000, 27,950 cp (630 down). bot.log turned over at 20:58: the first half of the window is in bot.log.1. One thing fixed (dodbot.py.pre-twins; restart 22:22 in Ouranos, state.json `repair_tried` zeroed):

  - **The round was about to stop.** Two "an elven chain gorget" are worn, one per neck slot, and both were damaged. `repair_trip` did `remove gorget`, `repair gorget`, `wear gorget` once: at 22:03 that mended one, at 22:16 it took the mended one off again ("an elven chain gorget looks fine to me!", "0 mended; still worn out") while the other had reached "in great need of repair". That is `REPAIR_BAD`, on which `round_ready` holds an attack round back, and every later try would have gone the same way. Now, when several worn items share a name, all of them come off, each is repaired by number (`repair gorget`, `repair 2.gorget`; shops.c `do_repair` takes `get_obj_carry`'s numbered form) and all go back on. 22:23: "(in great need of repair, 2 of them): ... looks fine to me! || The blacksmith charges you 1 electrum, 1 gold", "repairs done: 1 mended", both gorgets superb. The two bracers are the same case.
  - **Thirst does come, about every five hours.** 40 potions add 40 in two hours and the ticks take about 51 off, so from the 16:03 fountain the count reached 0 at 21:01: "travel water", a fountain (back to 50), and the round waited until four potions fitted again ("the stomach takes 1 more potions, 4 wanted" at 21:12; next fight 21:22, 21 minutes after the last). Working as meant; eight minutes lost per five hours.
  - `full_after` has learned nothing yet: with a dozen potions in hand the inventory takes two or three eggs or bananas at a time, and no meal has reached "You are full."

**A full meal refuses potions too (12-25).** 18:21–20:21: nine ninja leader kills (724k, 681k, 578k, 677k, 518k, 567k, 567k, 615k, 524k), tnl 16.7M → 11.2M, 2.8M/h. No flee, deaths 76, favor loved, alignment −950. 28,584 cp banked, about 500 cp an hour down: 40 potions (1,040 cp), two repair visits and food against some 80 cp a kill. The 18:23 change showed at 19:13: a fight ended at 546 hp, three potions at once, six more bought, five drunk, full hp at 19:15:37 (two and a half minutes; 17 on 12-25 17:35). Three fights drank one potion of their own (at 557, 621 and 548 hp), none refused. One thing fixed (dodbot.py.pre-foodfull; restart 20:25 at #6157):

  - **19:50–20:12 took 22 minutes.** The bot was hungry after the fight, bought six eggs and ate them to "You are full."; the next potion (19:52:50) was refused. misc.c refuses a potion at fullness 48 as well as thirst 48, an egg is 8, and six from empty land on it. `stomach_scan` booked the refusal as thirst 48, so `round_heal` drank nothing through the eight-minute rest that followed, and at 20:01 the round still read "the stomach takes 2 more potions, 4 wanted". For a Half-Troll one hunger point (4 off, half the ticks) clears a full stomach: two or three minutes.
  - Now a refusal our thirst count can't explain (under 46.5; thirst reaches 48 only past "nearing its capacity" or a fountain, and both are seen) is laid to the meal: state.json `food_full`, no potion counted as fitting for `FOOD_BLOCK` (280 s), thirst left alone. "You are full." sets the same mark; a potion that goes down clears it; `round_heal` tries one every 75 s meanwhile. Three refusals running with none down between and the thirst count is taken as wrong after all (48).
  - While a potion round is live a meal stops one short of what read "You are full." last time (state.json `full_after`, per food): five eggs, fullness 40, no block. The first meal after this restart still eats to full and learns the count.

**L78; potions before the sleep (12-25).** 16:21–18:21: L78 at 17:55, eight ninja leader kills (411k, 520k, 540k, 614k, 462k, the level, 543k, 449k), about 4.1M in the two hours (restarts and the first stomach wait took 12 minutes of it); tnl 16.7M. No flee, deaths 76, favor loved, alignment −950, 29,643 cp banked. Since the 16:40 restart the game has refused no potion and never said "nearing its capacity": 30 potions bought and drunk in 100 minutes (780 cp) and thirst stayed under 44, with no fountain visit. No fight needed its own potions (lowest 621 of 1342). He stands at x7, the oldest entry on the list. Repairs: hat 16:44, khopesh 17:26. One thing fixed (dodbot.py.pre-healorder; restart 18:23 at the Elaevyan landing):

  - **Three fights ended under 60% (707, 740, 542 hp) and were slept off first**: 10, 3 and 17 minutes in the healer room at about 20 hp a minute, with potions in hand, because `step()` rests under 60% before it reaches `round_heal`, and because `round_heal` kept the round's whole `need` (6) back, which after a fight begun with 6 in hand left nothing to drink. At 17:53 four potions then took it from 888 to 1279 in three seconds. Now `round_heal` runs before that rest too, and keeps back `potion_keep` (2) only: the 6 are for the fight, `round_ready` asks for them again before setting out, and a round short of them shops at once.

**The fillers work; a fountain shuts out the potions (12-25).** 15:15–16:21: five ninja leader kills (722k, 569k, 583k, 661k, 431k) at 12–18 minutes apart, no trip home, 18 new kinds onto the kill list in the hour (he stood at x5, two kinds from dropping off); tnl 7.95M (14:21) → 3.03M (16:21), 2.5M/h over the two hours and about 3M/h in the second. No flee, deaths 76, favor loved, alignment −915, 31,452 cp banked. A lantern went "to the ground in scraps" at 15:50 (replaced, 3 cp). Two things were wrong (dodbot.py.pre-stomach; restarts 16:30 and 16:31, in place in Ouranos):

  - **The fight's potions were refused.** 16:08, at 579/1349 with him "DYING": `quaff healing` twice, "Your stomach cannot contain any more." both times. The 14:26 note ("in a fight they work") was wrong. misc.c `do_quaff` refuses any potion from thirst 48 (or fullness 48), in a fight or out; each potion drunk adds 1; a tick (70 s) takes 1 off half the time (Half-Troll `Thirst_mod 0`); and `do_drink` at a fountain sets thirst to 50 whatever it was, on purpose ("so you could just continually drink from potions and fountains. Now it's fixed"). The round's walk drank at any fountain on its path every 20 minutes (written for the Ouranos foreman), five minutes before that fight. And while a refused potion stood in the fight loop's way the flee rules under it were never read.
  - **What the bot does now.** `stomach_scan` keeps a count of thirst from what the game says ("You quaff" +1; "Your stomach is nearing its capacity." means over 43; a refusal means 48; a fountain 49) and runs it down a point per 210 s (`THIRST_DECAY`; the mean is 140, so it errs full), kept in state.json `thirst`. A round with `attack` and `potion_heal` sets out only when 4 potions still fit (`POTION_ROOM`, config `potion_room`; "not setting out: the stomach takes 2 more potions, 4 wanted"), `round_heal` drinks between fights only what leaves 4 fitting, and the round's walk no longer stops at a fountain. In a fight a refused potion is logged and not counted as drunk, the flee rules apply at once, and one more try comes a minute later. After a restart the count starts at 46 (unknown).
  - **Started at 88%.** Warmup (+77 max hp) had cooled down by 16:18, the max read 1208, and "95%" let the fight start at 1186/1349 once warmup and frenzy were back. `warm_up` (split out of `warcry`) now runs before hp is judged for an attack round, in `round_heal` and before setting out, so the floor is 0.95 × 1285.
  - Sixteen fights in today's session log: 1.3–9.3% of his swings land (about 160 swings, 2–15 landing), 175–861 hp a fight, mean 458; four of the last eight went under 630 hp. The worn gear reads "good shape" to "a little run down", nothing near "need of repair", so this looks like the spread of a small count rather than the armour.
  - **Warmup "cramps" means it is already on.** skills.dat: the line is warmup's `Missvict`, what `spell_smaug` says when the affect is there. All 19 of today's fell inside the 40 minutes a warmup lasts, the bot tried again every minute (5 s of held commands each: "replies lagging" at 16:30), and after a restart it could not know. Now a cramp waits for the wear-off line (an hour at most), and state.json `warm_max` remembers the max hp a success gave.
  - **Dark at the stage.** Lights burn out every 20–40 minutes (nine "light from the bag" lines since noon), #6185 is dark, and "look in bag" then says "It is pitch black": no scroll found, visit put off two minutes (16:03, 16:39). `round_recite` now lights a spare (`light_trip`) and looks again.
  - Seen in game, 16:38–16:44 (restarts 16:33, 16:36, 16:40 for the two items above): "not setting out: the stomach takes 3 more potions, 4 wanted" for a minute, the walk from Blackmoor with no fountain stop, the fight from 1285/1349 (410,756 xp at x6, 477 hp lost, hat and visor damaged), then three potions down at once (819 → 1119). Not yet seen: a between-fight quaff stopped by "nearing its capacity", a fight's own potions going down, and the light fix.

**Fillers beside his room (12-25).** The kill list holds 20 kinds at L77–80 and the ninja leader leaves it only after 20 others go on it; the mainland sweep found three new kinds in 16 minutes, and the home rotation that does work takes 56. A survey of the area files (`shadowwood_fillers.md`; nothing tested in game) found 16 harmless kinds in three pockets within 24 steps of #6185, on top of the 8 the bot already kills there (two wolves, two wargs, four camp mobs): Kendermore west of #6108 (scout, wild boar, adult male and female, child, hunting dog, drunk, warrior: L5–25), the Temple of the Moon north of #6003 (Pilgrim, Priestess, acolyte, Priest: L32–40, 1,000–2,000 hp, no attack flags, every room NO_MOB) and Shadow Wood's east end (John, brown fox, brown bear, fallow deer). Killed in the same order each cycle, 24 kinds keep him and each other fresh. Opened at 15:10 (config.json.pre-fillers, `_fillers_note`):

  - `avoid_ranges`: 6005–6023 is now 6010 only, 6107–6111 is 6109–6111; new until-99 ranges for Kendermore's healer (#14920: L100, 100d10+1000 a hit, not a SAFE room), shops and bar (#14926–14931, #14934–14950), the Seven Holy Places below (#30665–30699), the temple's altar and west wing (#70002, #70019–70027: doors that lock with a key loaded nowhere), Dyla (#16100–16194) and the Theatre de la Vampyres (#50500–50599).
  - `closed_exits`: opened 6002 south, 6003 north, 6004 south, 6103 south, 6106 west; closed 6009 north, 6019 south, 6023 north, 14907 down, 14919 north, 14922 north, 14933 north and west, 70001 north, 70003 west. A script over shadowwood.are, kender.are, moon.are, rwcamp.are and daikomu.are finds two exits out of the 113-room set that are not closed: #6000 east (the way home) and #6135 south (Willowland, already fenced and mapped).
  - `avoid_mobs`: "kender storyteller" (L39, sanctuary, spec_cast_mage, sentinel in the square) and "chief of Kendermore" (L55, sanctuary).
  - Known costs: four kender kinds pick pockets (1–2% of carried coin a lift); the storyteller can be drawn into a fight in #14919.
  - Also 15:14: a scroll reading that fails is tried up to three more times, and a visit with no scroll read comes back in two minutes (two failed readings at 14:48 had cost ten).

**The hold let go early, and a potion is a drink (12-25).** 12:41–14:21: tnl 9.2M → 7.95M, only 1.25M in 100 minutes; three ninja kills (280k, 148k, then 722k), no flee, favor loved, 31,912 cp banked. What happened: the bot's kill list dropped him at 12:50 (an elephant), three slots before a replay of the session log does, so the hold ended; the 12:53 kill paid 280k and the pay check read it as x7 against his best-seen 711k (he was at x10); the 13:05 kill paid 148k at x11 (hp fell to 566, two potions drunk in the fight and one knocked from the hand) and only then did the hold return. At 13:21 the older rule ended the stay ("kill cap", a capped earner and 15 minutes without pay) and the bot went home: 22 island kinds in one sweep, a voyage back, and 722k from a fresh ninja leader at 14:19. That rotation took 56 minutes. Changes (dodbot.py.pre-holdfix; restart 14:26):

  - **Potions between fights** do not work the way 12:21 assumed: "Your stomach cannot contain any more." Out of a fight a potion is a drink, and the bot keeps itself watered, so about one fits per tick. Five tries in two seconds were refused, each was counted as drunk, and the false count ("6 in hand") sent it shopping. `round_heal` now counts only "You quaff", and waits 75 s after a refusal. In a fight they work (13:05).
  - **The pay check's yardstick**: the round's `fresh` (812,500: the worth cap × 1.3 × 5/4) gives a floor of 0.85 × 1.283 × fresh under the best-seen figure, so 280k at a count of 0 reads as x10 and the hold comes back at once.
  - `round_count` takes the config's mob name before the one learned from a kill line.
  - **No re-rating trips while a round is live**: at 12:42–12:46 a re-rating target on the Blackmoor side and the grind's on the Elaevyan side took the boat six times in four minutes.
  - Not fixed: why the bot's list ran three slots ahead of a replay by 12:50 (they agree again now). And the mainland sweep is slow: three new kinds in 16 minutes at 12:38. A survey of Shadow Wood's own mobs, for a supply of kinds beside his room, is running (`shadowwood_fillers.md`).

**Ten ninja leader kills: the shield, the kill list and the sleep (12-25).** 10:06–12:23: ten kills, none fled, no potion drunk: 590k, 711k, 635k, 628k, 480k, 432k, 527k, 507k, 453k and one more, for 99–625 hp each (mean about 330); tnl 16.0M → 9.5M at 12:21 (1.9M/h against 0.5M/h on the foreman alone), favor loved, alignment −918. Three things were wrong (dodbot.py.pre-repairfix; restarts 12:23 and 12:26, both in place at #6185):

  - **The shield.** It was back at "in need of repair" (3 of 6) after nine fights: about a point every three. The 11:22 repair failed without saying so: "a stray cat leaves north." was read as the reply to `remove shield`, the shield counted as stuck, `wear all` put it back unmended, the log said "all mended" and the next try was two hours off. `repair_trip` now waits for each command's own answer (`remove`, `repair`, `wear`), reports what was mended, tries again in 10 minutes if anything is still worn out, and runs every 20 minutes at most (`REPAIR_GAP`). A round with `attack` does not set out on gear worse than "in need of repair" (`REPAIR_BAD`).
  - **The kill list.** He stood at x10 (the next kill pays half, the one after 22%) and nothing was clearing the list: every gap between fights went on sleep, 33 hp a minute. His first two kills were booked lineless ("~the ninja leader", 2) and the rest under the round's line (7), so the stay read 78% of fresh pay and no sweep was due: `note_line_kill` merges a round mob's keys. A round with `hold_at` (9) now waits while its mob has that many kills on the list (`round_held`), for `hold_max` 45 minutes at most; the filler sweep runs while it waits, and fillers are not held back by a round that is itself held.
  - **The sleep.** `potion_heal`: potions of healing in hand over the round's `need` (6) are drunk between fights, one a step, when hp is under `min_hp` and 80 or more below the top (`round_heal`, before `step()`'s 70% rest). `wants` is 12, and a round with no spare left shops at once. Three potions are 78 cp against nine minutes asleep; a kill drops 80 cp and the bank holds 31,700.

  - **Gear is being destroyed.** That 12:28 girdle purchase attempt was not a second girdle: the first was gone. fight.c `damage()`: every hit over 10 damage picks a random wear slot, and if the item there resists less than the damage, a coin flip damages it. act_obj.c `damage_obj`: armour loses a point (scrapped at 0), lights and containers likewise, and anything else is scrapped at once. The foreman's hits rarely pass an item's resistance; the ninja leader's ~103 do. Twenty "gets damaged" lines in ten fights: the gem of the tribesmen (held), the heavy ring of iron and the girdle of fire giant strength (701 cp on 12-19) "fall to the ground in scraps", and the gorgets, chainmail, cape, gauntlets, sleeves, thongs, bracers and shield each lost points. At about 10% a fight a new girdle lasts ten fights, so it is off `gear_buy` (config `_gear_buy_note`; restart 12:40) and the 821 cp held for it went back to the bank. Armour is mended by `repair_trip`: 12:37 "The blacksmith charges you 4 copper, 3 silver, 1 gold", "repairs done: 1 mended", shield superb. Expect roughly 7 armour points an hour to mend, a few hundred cp.
  - **First hold**: 12:38 "round ninja: not setting out: x10 on the kill list: clearing it first", "filler sweep: … The ninja leader (round) x10 (50%)"; the sweep went up to Ouranos for the drunk and on to the camp.

**L77; the ninja leader (12-25).** The foreman pays 2/10 at L77 (53k–159k a kill, about 0.5M/h, 35 hours to L78) and nothing at L79. Gangien approved the survey's one earner (`next_ground_L76.md`): the ninja leader, daikomu.are #27509, L80, 20,050–20,500 hp, bo staff ~103 a hit, sentinel, not aggressive, invisible, alone in Daikomu's NO_MOB entrance room #27517, one step west of Shadow Wood #6185. He pays the worth cap at L77 (~812k before the roll), 10/13 of it at L80. The model puts a fight at a third of the bot's hp on average (435 of 1,342 at L77; 1 in 100 over 1,007), checked against the log only for L50–69 mobs.

  - **Way in** (config.json.pre-ninja): `closed_exits["6150"]` west is open again; `avoid_ranges` 6152–6201 is split round the ten trail rooms (#6157, 6158, 6159, 6160, 6172, 6173, 6182, 6183, 6184, 6185: shadowwood.are, every side exit leads into a range still shut, and each is in `closed_exits` as well, since stepping into a shut room shuts the room it came from); Daikomu #27500–27516 and #27518–27599 are shut, and #27517's northwest exit is closed. The bot never enters the streets, where six L80 spec_guard Peacekeepers walk.
  - **The round** (dodbot.py.pre-ninja): rounds can now start the fight themselves. New fields: `since_level`; `attack` (the `kill` keyword; `kill` is also the look: "They aren't here" when he isn't back), `line` (the name the fight is booked under); `stage` and `enter` (walk to the room next door, then step in); `route` (directions from a mapped room, for a way never walked: `move()` maps it); `recite` and `recite_span` (a scroll read at the stage, again after 100 s: detect invisibility, 5 cp); `need` (items that must be in hand: five potions of healing); `rest` (sleep where it stands when the round is due and hp is between 70% and `min_hp` 0.95); `flee_pause` (after a flee, no visit for six hours; after two at one level, none until the next; a flee into his own area is left by scroll, since a mob that was attacked swings first next time).
  - **Supplies**: config `wants` adds to WANTS: seven potions of healing (26 cp, Jenia #17025) and eight scrolls of detect invisibility (Brehman #17013). A live round short of them shops at once and draws the coin from the bank. Potions a round needs stay in hand (`stow()` bagged all but one), and a quaff now takes one off the stack (`self.inv.remove` dropped the whole kind, so a second potion of the same name was never drunk in that fight).
  - **First fight, 10:06:25–10:07:48**: the scripted route mapped the ten rooms and #27517 (2,522 rooms), the scroll took ("Your eyes fixate"), and he died in 83 s for one hit taken (1,323 → 1,224 hp), no potion, 590k xp and 80 cp. Three flaws showed and were fixed at 10:11: `kill leader` went out before frenzy had answered (after a warmup the game holds the next command; `cmd()` came back empty, the kill read frenzy's reply, `fight()` saw no fight and the walk code picked it up): `warcry` now waits for frenzy's own answer. A scroll reading can fail ("You failed."), and it was counted as read: it now tries a second scroll. And FOOD_ITEM's "roll" matched "scroll", so a detect invisibility scroll came out of the bag to be nibbled: scrolls and potions are never food.
  - **Second fight, 10:19:50–10:21:16**: 711k xp, 1,299 → 1,127 hp, no potion. The reply mix-up came back one command earlier: the warmup's answer was the late one, `kill leader` read frenzy's, the fight began two seconds after `fight()` had given up, and the round logged "nobody home" while the general fight code won it. The cause is wider than frenzy: the game holds a command while an earlier one's wait runs (recite, warmup and frenzy take seconds each) and `cmd()` gives up after 4 s, so answers run a command or two behind. Fixed at 10:22: warmup and frenzy each wait up to 8 s for their own answer, and `fight()` reads on for up to 6 s after `kill` until a fight shows or the kill's own answer does (`KILL_ANSWER`).
  - **On the fixed code**: 10:25 he wasn't back ("They aren't here" read correctly, four looks in 70 s, "nobody home"); 10:31:42–10:33:05 the third fight ran inside the round: 635k xp, 1,304 → 865 hp (439 lost, the model's mean), no potion, "round ninja: fought in #27517", then a rest at #6185. Three fights: 99, 172 and 439 hp lost, 1.94M xp in 27 minutes, alignment −1000 → −950 a kill (the fillers bring it back). Frenzy's +63 hp lapses within minutes, so a fight starts at about 91% of its frenzied maximum; `need` is six potions and `wants` eight in config.json from the next restart (five and seven are loaded now).

**Backups pruned (12-25).** At Gangien's request the 288 older `.pre-*` backups (53.9 MB) named in the entries below were deleted. One of each file remains as a rollback point: `dodbot.py.pre-repair`, `config.json.pre-repair` and `README.md.pre-repair` (12-19 18:40, before the repair trip), `state.json.pre-rounds` and `map.json.pre-rounds` (12-18). Logs, the survey notes and `map.sigs-old.json` were left. Also 12-25: the machine restarted at 00:10 and the bot was down until 01:30; the state, map and config files came through intact, and null padding at the end of the three logs was trimmed. The restart also emptied the session scratchpad under `/tmp`, so the survey and simulation scripts the entries and `next_ground_L*.md` point to (`ng57/`, `ng76/`, `killsim2.py`, `rot.py`) are gone; their results are in those notes.

**L76; the foreman is nearly spent, and the first repair (12-24).** Five days unattended (the loop was off 12-19 19:00 to 12-24 12:57): L62 → L76, EXP 232.61M → 429.22M, no flees (the last was 12-18), deaths 76, favor loved, 441 cp in hand and 28,251 banked. Levels came every 3.5–5 hours to L69 and every 7–18 after: the foreman is L69, so he paid 9/10 of his worth at L70 and 3/10 at L76 (xp_compute: victim level − ours + 10 tenths). The rounds ended at L71 (`until_level` 70) and the ordinary grind kept visiting him, 18–20 kills every four hours: 25.0M on 12-23, 7.9M in the first twelve hours of 12-24 (0.66M/h, 81k–149k a kill). He pays 2/10 at L77, 1/10 at L78 and nothing at L79; tnl 9.6M, about 14 hours. Every higher area is shut in `avoid_ranges` until 99 from the bot's lower levels, and the map has stood at 2,511 rooms since 12-18.

  - **Survey** (`next_ground_L76.md`, from the area files and source, nothing tested in game): nothing of L72–90 is both reachable and clean at L76. What there is sits in Daikomu, 11 steps past #6150. (1) The ninja leader, #27509, L80, 20,050–20,500 hp, alone in the NO_MOB entrance room #27517, sentinel, not aggressive, invisible: 812k a kill at L76–77, 625k at L80, 500k at L82, for a mean 469 hp a fight at L76 (90% under 769, 99% under 1,060, of 1,328); about 1 fight in 10 passes 60% of hp without potions, 1.6% with three potions of healing, 3.4% at L79 without. (2) The Geisha guardian, #27507, L70, behind a door at #27510, eight rooms into streets walked by six L80 spec_guard Peacekeepers: 312k at L76, nothing at L80, 112 hp a fight. (3) A stern monk, not before L82. The model is checked against the log only for L50–69 mobs. Not enabled: opening Daikomu is Gangien's decision (asked 12-24).
  - **Repairs** (dodbot.py.pre-repair, config.json.pre-repair; restart 13:41). The survey noticed the elven shield reading "in need of repair". Armour loses a point of its AC value on some hits that land and is scrapped at 0 (fight.c `damage_obj`); the shield has 6 points and was at 3, and the bot had no repair routine at all. `repair_trip` (after shopping in `step()`): worn gear reading "in need of repair" or worse, within 60 steps of config `repair_room` (#16948, Orun's Hammer and Anvil in Blackmoor): withdraw up to 3,000 cp, `remove`, `repair`, `wear`, at most every two hours. First run 13:41:27–13:41:45: "The blacksmith charges you 5 copper, 2 silver, 1 gold", shield back on, "all mended", the spare coin banked again.

**L62; the rounds run past L66 (12-19).** 16:38–18:37: L62 at 16:50, EXP 226.47M → 232.61M (+6.14M in 2 h, 3.1M/h; tnl 5.72M), no flees, favor loved, 294 cp in hand and 3,783 banked. Nine rounds, all fought: a level, then 706k, 667k, 657k, 489k, 571k, 554k, 644k, 733k (average 628k). No sweep, no pay-check line, no "attacked while resting" (the `fight()` wait holds). The first six came 11.3–11.7 min apart; the last three waited at the tent (6, 8 and 10 looks in) and came at 13.5, 13.8 and 15.1 min. That is the camp's own clock, not a fault: db.c `area_update` ages each area on a random 30–90 s pulse, resets at age 14 if no player is in it (15 otherwise) and restarts at 0–3, so a reset comes every 11–15 pulses whatever the kill time. Once a round has waited for one, every later round starts just after a reset and waits for the next: one kill per reset, 12.5 min on average. The looks in put the bot inside for about 8 s of each 21, so about one reset in three slips a pulse; not worth a change. Also from the source: a fight's damage xp drops a tenth every 24 rounds (fight.c `violence_update`, 72 s), and the foreman's alignment is −100, so there is no alignment bonus: his ~812k comes from the worth cap × 1.3 × the played-time 5/4. Changes (dodbot.py.pre-taper, config.json.pre-taper, restart 18:40):

  - Round `until_level` 66 → 70 with `level` 69. Past L66 he doesn't stop paying, he tapers: 12/13 of the cap at L67, 11/13 at L68, 9/13 at L70. At 66 the rounds would have stopped with nothing set to replace them.
  - `round_scale` scales the pay check's best-seen figure by that taper, so a fresh kill at L68 doesn't read as "the game still lists it".

**The rotation holds his pay (12-19).** 14:52–16:38: EXP 221.54M → 226.47M (+4.93M in 1 h 46 min, 2.8M/h; tnl 11k at 16:40, L62 on the next fight), no flees, favor loved, 523 cp in hand and 2,772 banked. Nine rounds, all fought, 11.0–11.7 min apart: 551k, 388k, 772k, 854k, 690k, 643k, 502k, 536k, 497k (average 604k; the window before averaged 440k). Between rounds the bot kills what is off its list (plains townsfolk and the nomad at no hp, wolves, the tunnels' trapper, cave fisher and spider, the dwarven boy, a dwarf or two at 30–160 hp) and sleeps the rest; no round set out late. At 15:20 the pay check read 388k as "the game still lists it, counting from 7", and the game dropped him before the next round. Two things seen, both fixed (dodbot.py.pre-payup, restart 16:40):

  - The count ran on from that 7 through 772k and 854k to x9, and a sweep started at 15:42 for an earner the game had at x2 (four minutes in the tunnels, no round lost). Pay evidence now works upward too, for a round's mob: paid over 1.2 of what its count allows against the best seen, and the count drops to the highest the pay allows (772k at x7 gives x3).
  - `fight()` left at once when the reply to `kill` came a prompt late (15:57 the baker, 16:34 the drunk): the grind went on to `sleep` with the fight under way (the game refuses it) and the fight was run from the rest loop with no room line. It now reads up to two more prompts for the fight before leaving.

**The foreman stayed on the kill list (12-19).** 12:37–14:37: EXP 216.09M → 221.54M at 14:52 (+5.45M in 2 h 15 min, tnl 5.45M at L61), no flees, favor loved, 372 cp in hand and 2,431 banked. Eleven rounds, all fought, but their pay fell: 414k, 357k, 336k, 185k, 109k, 109k (12:48–13:49), then 851k, 760k, 772k, 593k, 586k. Cause: the 10:38 change. With Ouranos' dwarves on `avoid_mobs` nothing new went on the kill list between rounds. The loop held about 14 kinds (foreman, three camp workers, Orarc, four wolves and wargs, the dwarven boy, four plains townsfolk) and the list has 16 places at L61 (handler.c `add_kill`: first in, first out, by vnum), so nothing pushed him off it. Fitting pay to the (20−n)/20 table, the game listed him from 11:14 to 13:49, 14 kills, to x13. He dropped off only when a patrol of the Tunnels under Orborlon (trapper, cave fisher, two spiders) and the townsfolk at #10552 happened to add ten kinds at 13:40–13:51. The bot's own list, by name, had dropped him at 12:03 (a monk), so the filler sweep stood down on a count of 1–5 while he paid a fifth. A replay of the session log (scratchpad `killsim2.py`) shows the by-name list and the game's drift apart both ways; a simulation (`rot.py`) gives the loop without the dwarves 2% of fresh pay in the long run, and with five more kinds killed only while off the list 80–90% for one or two filler kills a round. Changes (dodbot.py.pre-filler, config.json.pre-filler):

  - `avoid_mobs` no longer names the cleaner, the baker, the muffin woman, the drunk or "dwarven villager" (the blacksmith stays on it: two wins, cost unknown). The existing rule makes a 0-xp kind prey while a stay earner is listed and the kind is off the list.
  - A 0-xp kind doesn't hold up a round (`round_pending`, in `prey_ok`): none inside `FILLER_LEAD` 120 s of a round coming due, and one rated stronger than us only with `FILLER_HP` 7% of hp over the round's `min_hp`. Favor and coin kills are exempt.
  - Pay evidence the other way, for a config round's mob (`note_line_kill`): paid under 0.55 of what its count allows against the best ever seen (`best_xp`, 902k): the game still lists it, and the count is raised to the lowest the pay allows, 10 at most (it can start a sweep, not end the stay). On the 12:36 kill (376k at a count of 2) it gives x8; the game had x7.
  - Rooms where a guard stood within ten minutes are not prey (`guard_in`, in `has_prey`): a light grey wolf beside the gate guard at #31009 drew the bot back from every look round Ouranos, 154 walks in the 14:00 hour, awake at 463/710 mv.
  - Errands wait while a round walk is under way (`round_under_way`): at 14:49 and 10:00 a shopping or bank trip started from the Elaevyan landing, took the boat back to Blackmoor, and the round set out again 90 s later.

  - A nap ends when a round comes due (`round_due`, in `sleep_until_healed`): with nothing to hunt the idle naps run two minutes each, and the 15:01 round set out at 15:03:50 because one began 7 s before it was due. Loaded by a second restart at 15:07.

  First cycle on the new code (restart 14:52): two villagers and the drunk in Ouranos (59 hp and 30 s for the second villager, none lost to the drunk), a rest after each, no walks to #31009, and the 15:06 round paid 551k after five looks in.

**L61; a lantern burned out during a wait (12-19).** 10:37–12:37: L61 at 12:24, EXP 211.13M → 216.09M (+4.95M), tnl 10.52M, no flees, favor loved, 415 cp. Eleven rounds, 376k–726k, 11.4–12.5 min apart; with the dwarves off the list the bot sleeps in Ouranos between them. The wait outside the camp worked at 10:57 (nine looks in, then the fight). At 11:10 the lantern burned out on the third look in, `walk()` stopped in the dark and the round ended as "nobody home" after 49 s; the bot then flew up to Ouranos and came down two minutes later for the second look (17 minutes kill to kill, and a scroll). The filler sweep ran once (12:01, foreman x9 at 55%, two minutes) and he was fresh at 12:13. Changes (dodbot.py.pre-waitlight, config.json.pre-waitlight):
  - `round_go()` walks between the tent and the waiting room in up to three tries, lighting a spare when the light is out.
  - After an empty visit the bot goes to the waiting room, and `retry` is 120 s, inside the 150 s in which it waits where it stands.

**The dwarves come off the prey list (12-19).** 08:37–10:37: EXP 205.61M → 211.13M (+5.53M at L60, tnl 4.87M), no flees, favor loved. Nine rounds, all fought, 584k–779k each, 12.1 min apart on average. Two gaps of 16–17 minutes: at L60 a dwarf spawned a level or two up (number_fuzzy) still pays 50–66k, "pays experience again" put the kind back on the forced prey list, and the next one paid 0 and cost 136 hp, so the round waited five minutes for its 90%. A 66k fight against half a foreman round. Config (config.json.pre-nodwarves): the five dwarf lines are out of `prey_lines` and in `avoid_mobs` (with "dwarven villager" and "dwarven drunk" for their other room lines); `rounds` `every` 600, now that a wait is cheap (outside the camp, to 15½ min after the kill). At 09:54 the bot bought a girdle of fire giant strength again (701 cp) to replace the worn-out belt.

**L60; the first empty tent (12-19).** 06:37–08:37: L60 at 08:19, EXP 200.39M → 205.61M (+5.22M), tnl 10.39M, no flees, favor loved, 459 cp in hand. Eight rounds fought at 12–13.5 min; the L60 changes held (the dwarves are marked "no experience" and left alone but for the odd filler kill, and the bot still sleeps in Ouranos between rounds). At 08:22 the round found the tent empty, looked in nine times over 182 s and left 14 min 57 s after the kill; the next visit was 11 minutes later (08:38, 667k). An empty camp resets at age 14 after restarting at 0–3, so he can be up to 14 minutes and a tick away, and the bot standing in #8001 held the reset back to age 15. Changes (dodbot.py.pre-waitroom, config.json.pre-waitroom):
  - The wait runs to `back_by` (930 s) after his last kill (`state.round_kills`), at least `wait`, at most 7 minutes.
  - It waits in `wait_room` #6151 (Shadow Wood, no-mob, three steps out), so the camp is empty when its age comes up, and walks in to look every 15 s.
  - An empty visit is tried again in `retry` 180 s, up to three times, not after a whole `every`.

  The dwarves were marked "no experience" during L59 already (07:08, 07:26, 07:45: the kill line read 0), so the last hour of L59 was the foreman alone.

**L59; a 470-hp foreman fight (12-19).** 04:37–06:37: L59 at about 05:00, EXP 193.64M → 200.39M (+6.75M), tnl 4.99M, no flees, favor loved. Rounds every 12–13 min now (05:33, 05:46, 05:58, 06:11, 06:23), the dwarves at about 60k a fight. The 05:46 round took the bot from about 1,030 to 557 hp: seven rounds against a long-lived foreman and 11 of his 47 swings landing (7 is the mean). From the 85% it was allowed to start at, that fight would have reached the 40% flee line. Waiting on the ground for a round nearly due worked (05:57, from the cathedral). Changes (dodbot.py.pre-l60stay, config.json.pre-l60stay):
  - `rounds` `min_hp` 0.9 (it was 0.85).
  - The stay-put in a `rest_here_areas` area also holds while a config round was visited within the hour. From L60 the dwarves pay nothing; an hour later the "paid within the hour" test would have lapsed and the grind would have roamed the mainland after 0-xp fillers between rounds. Ouranos stays the place to sleep: the camp resets a minute sooner with nobody in it, and a round nets about +50 cp after the scroll.

**The fillers hold the foreman's pay; ready for L60 (12-19).** 02:37–04:37: EXP 186.99M → 193.64M (+6.65M at L58, tnl 1.48M), no flees, favor loved, 422 cp in hand and 371 banked. Since the camp workers joined the round the foreman has paid 774k, 651k, 687k, 690k, 675k (500k and 418k at the ends): his count is reset by the list turning over, as planned. A round costs 0–210 hp; the 04:25 one began at 826 and ended at 614/1009, and the bot rested nine minutes in Blackmoor's cathedral. Changes (dodbot.py.pre-l60, config.json.pre-l60):
  - `rounds` `every` 660 (it was 720): kill to kill ran 13.2–15.3 min, most of the slack being naps and dwarf fights before it sets off; he has been home on every visit.
  - On the ground with a round due within 150 s the bot waits where it is: at 04:37:46 it flew up to Ouranos and the round took it down again 8 s later.
  - `sleep_until_healed` steps out of a `rounds` room before sleeping. From L60 Ouranos stops paying and the stay patrol will keep the bot around the camp, where "resting while mobs respawn" rests wherever it stands; asleep in the tent it would take his opening round doubled.
  - `prey_lines` no longer forces a line seen to pay 0 at this level (`noxp`): the L50 dwarves pay nothing from L60 and would have gone on dying for it.

**L58; the camp's workers as kill-list fillers (12-19).** 00:37–02:37: L58 at 02:09, EXP 179.77M → 186.99M (+7.22M), tnl 8.12M, no flees, favor loved, 435 cp in hand (rounds net about +200 cp an hour). Eight rounds in the window, one every 14–14.5 min, all fought: 902k (fresh), 785k, 527k, 540k, a level, 448k, 340k. Six to eleven dwarf fights an hour at 51k–186k: hp is the limit there, not time (a round costs 45–250 hp, a dwarf about 70, and sleep gives back about 37 a minute), so the bot is asleep most of the time between rounds and looking round sooner would not add fights.
  - **The foreman's pay was sliding with his count** (x7, 0.7×). With 15 slots a kind stays on the list 15 / (kinds killed each cycle − 15) cycles; the commute kills 16–17 kinds a cycle, so 7–15 cycles. `rounds` now has `after`: rooms #8002, #8005, #8008 (quartermaster L36, Orarc L6, Loriaf L14, talk-only progs), visited after the fight; `pick_target` fights what is there and off the list. That makes 19–20 kinds a cycle, about three cycles a kind. Orarc's room line needed a `line_keywords` entry.
  - At 02:52 `fight()` returned before the quartermaster fight showed in the prompt and the walk on met "you are still fighting": the loop now waits up to 3 s for the fight and sees it through.
  - At 02:53 "no scroll of flying" with two in the bag: a late `who` reply shifted the listings by one and the bag read as the pack. `take_link` lets the stream settle and looks once more before giving up.

  - **The 8-hour stay cap** ended the stay at 02:58 ("8 hours up") though it was paying 3.6M an hour: a scroll, the walk home, a 20-minute rest and a 50 cp fare for nothing. `MAINLAND_MAX` is now 24 h and `MAINLAND_MAX_REST` 0 (dodbot.py.pre-longstay). Restarted at home at 03:06: it banked 302 cp, sailed at 03:08, landed at 03:12, and the round from the landing paid 500k at 03:14; Orarc died as the first `after` filler.

  Backups: dodbot.py.pre-roundafter, config.json.pre-roundafter, dodbot.py.pre-longstay.

**Foreman rounds on the reset clock (12-19).** 22:37–00:37: EXP 173.19M → 179.77M (+6.58M, L57 at 23:25), tnl 5.42M, no flees, favor loved, 160 cp in hand and 69 banked (each round nets about +50 cp: 59–69 from the foreman, 16 for the scroll back up, 2 for the boats). Rounds at 23:54, 00:11 and 00:27 paid 775k, 629k and 605k for 45–190 hp; the dwarves pay 115k–230k and were pushed off the kill list by the commute's fillers without any sweep or trip home. The rounds came 16.4 min apart (930 s plus the walk), but db.c `area_update` resets an empty area when its age reaches 14 (15 with a player in it) and restarts it at 0–3: every 11–14 minutes, so he is back at most 14 minutes after a kill. Changes (dodbot.py.pre-roundwait, config.json.pre-roundwait):
  - `rounds` foreman: `every` 720 (back about 13 min after the kill), `wait` 180, `kw` "mahn-fehron".
  - `round_trip()` waits at the door when he isn't back: out, 15 s, in again, for up to `wait` seconds (our being there holds the reset to age 15). It knows its own kill by `kw` in the dead mob's name, so a wolf or the Ouranos drunk on the way doesn't count.
  - It drinks at the first water on the path (Blackmoor Square's fountain) at most every 20 minutes: at 00:23 thirst alone took it down from Ouranos three minutes before a round, a scroll of flying to come back.

  The 00:39 restart's round: 34 steps after the drink, 504k (his fifth kill on the list), 13.3 min after the last.

**L57; the Road Workers Camp foreman, and a kill list half the size we thought (12-18).** A survey of the area files for L57–68 earners (`next_ground_L57.md`, re-judging the L51 survey's rejections) found one clean one: Mahn-Fehron, foreman of the Road Workers Camp (rwcamp.are #8003: L69, 60d60+600 hp, 4d5+5 and a spiked mace, no attack or defense flags, no spec, alone in a dead-end tent). He is aggressive and invisible, so the tent looks empty and he swings first ("fades into existence"). He pays the 1.3× cap until L66. The way is Tredric's boat and the Willowland road to #6101, then `w #6102 w #6103 n #6150 n #6151 n #8000 n #8001 w #8003`: seven new rooms, all dark, nothing above L13 on them.
  - **config:** avoid_ranges 6102–6103 dropped and 6150–6201 cut to 6152–6201; closed_exits #6101 west removed, #6103 south/up, #6150 west (the road to Daikomu and its L80 spec_guards) and #6151 east added; `rounds` holds the foreman (every 930 s, hp 85%+, until L66, step out east after).
  - **`round_trip()`** walks to a `rounds` room when its time is up, waits a few seconds for the swing, fights, and steps out (a sleeper there would be found by the respawn). Only on a mainland stay, with favor good and a scroll of return in hand. Up in Ouranos the grind stays put, so without this nothing would ever send it there.
  - **First fight (23:25):** the restart's exploring walked it in at 946 hp. Four rounds, 105 hp lost, 155k on the kill line (about 850k in all), **L57 on the kill**, 49 cp and 2 sp on the corpse. The camp's quartermaster (L36) died as a filler.
  - **Kill list size:** `killtrack_size()` was `(level+3)*25 // 50`; handler.c divides by LEVEL_AVATAR, which is MAX_LEVEL − 15 = 100. The game remembers 14 vnums at L56 and 15 at L57, not 25. Rotations killed about ten kinds more than they needed, and kinds the game had dropped still counted as listed, so fillers went unkilled. With a foreman trip every 15 minutes passing a dozen filler kinds, the earners may now be pushed off the list without a trip home.
  - **Lineless kills** are counted under "~name" in `linekills` (the foreman has no room line).
  - A `closed_exits` entry taken out of config is now unblocked at startup (apply_avoid only ever added it).
  - **Not taken up:** Daikomu's librarian (L60, in a library that must be sealed against roaming L80 spec_guard Peacekeepers) and Darigan in the dwarven village (L60, about 500 hp a fight, roughly one fight in six ending in a flee). Both trade favor for xp.

  - **First scheduled round (23:53):** 44 steps, 63 s from the village to the kill, 45 hp lost, 775k paid, 59 cp and a silver piece. The round and the four dwarves together are worth about 1.5M per 15-minute reset at L57.
  - **Filler sweep instead of the trip home** (dodbot.py.pre-sweep). With 15 slots, a handful of 0-xp kinds near Blackmoor push the earners off the list. From 60% (`SWEEP_PAY`) `grind()` walks to the nearest known room (within 80 steps) holding a kind that is off the list, pays nothing, has 5+ wins with 20 wins to each flee or death, and is rated no stronger (`filler_line()`). The kill-cap trip home is kept for a stay still under 30% after 40 minutes of that (`WORN_HOME`). First sweep 23:38: elephant, horse and tower clerk, two minutes.
  - **The list model corrects itself from pay.** The game counts vnums and the bot counts names, so the game drops a kind sooner (three villager vnums and the boys' take slots the bot's list doesn't count). A kill that pays 2.2× what its count allows resets that line to 1 ("fresh again, counting from 1"): at 23:51 the cleaner "x14" paid 220k.
  - **Flying scrolls for the commute:** under two in hand the shop reserve is 10 cp (it was only so with none), and on the ground with under two the bot shops before the climb rather than from the top of it.

  Backups: dodbot.py.pre-rounds, dodbot.py.pre-sweep, config.json.pre-rounds, state.json.pre-rounds, map.json.pre-rounds.

**A clean window; the dwarves are running out (12-18).** 20:37–22:37: EXP 167.43M → 173.19M (+5.76M at L56, tnl 2.42M), no flees, favor loved, 140 cp in hand and 117 banked. The 20:41 restart stayed up (no practice trip, no shopping trip); one climb in two hours (water at 20:57). Fights paid 240k–310k fresh and 105k–180k by 22:30 with the four dwarves at 4–9 kills (`stay_worn` ratio 0.65; it rotates under 0.30). The dwarves pay 0.3× at L57, 0.2× at L58 and nothing at L60, so a survey of the area files for L57–68 earners was started; its report goes to `next_ground_L57.md`. No code changes.

**L56; grounded 38 minutes for want of a 16 cp scroll (12-18).** 18:37–20:37: L56 at 19:39, EXP 162.72M → 167.43M (+4.7M), tnl 8.9M, no flees, favor loved. After the 18:43 rotation the dwarves paid 230k–350k a fight again (2.56M in the 19:00 hour). Then the level-up walked the bot down to Blackmoor's skills master, who had nothing to teach, with no scroll of flying left. A food trip went to the nearest food shop (#16946), where "A standard ration" (8 cp) bought iron rations by one keyword: five of them, the whole 113 cp purse. `shopping_trip` could not buy the way back up: `SHOP_RESERVE` (100 cp) held back what coin it had, nothing withdrew the 117 cp in the bank for flying scrolls, and when mainland kills had paid for three scrolls (20:06) the link stayed shut on its timer until 20:22. It hunted 0-xp mainland kinds from 19:44 to 20:22 (they dropped ~240 cp, and pushed the dwarves off the kill list). Fixes (dodbot.py.pre-grounded):
  - `handle_practice` reads `practice` where it stands and makes no trip when no skill is under the trainer's 17% (`PRACTICE_CAP`).
  - A food stop buys by every word of the name (`buy_exact`) and stops once it has spent 12 cp (`FOOD_SPEND`).
  - With no scroll of flying in hand, a shop may take the purse down to 10 cp for one (`FLY_RESERVE`, `shop_reserve()`), and `shopping_trip` withdraws enough for the three kept.
  - `unblock_fly()` reopens a fly link shut for "no flying scroll" as soon as one is bought.
  - Up in a `rest_here_areas` area with a flying scroll in hand, only a WANTS item that has run out (not one that is short) starts a shopping trip: a 3 cp lantern took it down at 20:40 and cost a 16 cp scroll, ten such climbs that day.

  Restarts at 20:40 and 20:41 loaded these and the mob-started-fight line count. A bot stopped in Ouranos logs back in where it stood.

**A stay ends once its earners are worn, by room line (12-18).** 16:37–18:37: EXP 161.07M → 162.72M (+1.65M at L55, tnl 3.72M), no flees, favor loved. The machine rebooted at 17:08 and the bot was down until 17:56 (it logged back in at Ouranos). Pay per fight had sagged to 15k–75k for three of the four dwarves, and the stay from 13:23 was never ended by the kill cap: `capped_far` waits for 15 min without 30k, and with four earners killed in turn one always paid. The game counts kills by vnum; the bot's list is by short name, and the cleaner, the cook and the muffin woman all die as "a dwarven villager" (x44). The bot now also counts kills by room line (`linekills`: kills, best pay, last kill; dropped when the kind enters or leaves the kill list). `stay_worn()` ends the stay as "kill cap" once the stay's earners would pay under 30% (`WORN_PAY`) of their fresh worth on the next kill, weighted by each line's best pay (`cap_mult`: (20−n)/20, halved past 10, a third past 15, 0 from 20). That is about three of four past the 11-kill halving. It needs 120 cp in hand and bank (`WORN_MIN_CP`) for the way back. At the 18:43 restart it fired at once (muffin woman x9 55%, cook x14 15%, cleaner x16 7%, drunk x13 18%) and the bot went home to rotate. The rotation took 15 min (home 18:43, sailed 18:52, first dwarf 18:58) and the next fights paid 232k, 292k and 350k (the cleaner had paid 15k). Fights a mob starts have no room line (10 of 128 paid fights on 12-18); a later patch counts them when the dead mob's short name belongs to one line only. It is in the file but loads at the next restart. Backups: dodbot.py.pre-wornstay, state.json.pre-wornstay.

**L55; looking past the dwarves (12-18).** 14:37–16:37: L55 at 15:13, EXP 155.41M → 161.07M (+5.7M), tnl 5.30M, no flees, favor loved. Pay per fight is down to 50k–350k (L50 dwarves pay 0.5× at L55, 0.4× at L56 … 0 at L60, plus repeats). A scan of area.lst for L55–66 mobs that are not aggressive, have no parry/dodge, aren't spec_guard, have resets and under 9,000 hp found 15. The best on paper are Legacy of Xchantharus' Bwani hunters (L56, ~7,775 hp, 10d4+24, align +400, ~690k at L55), but xchan1.are is a dungeon of aggressive L60–76 sentinels with 11 death rooms, aggressive Tech'opi warriors (L56) beside the Bwani, and no mapped entrance (exits to #15404, #32000, #32200). Not for now; the dwarves stay the ground while they pay.

**L54 (12-18).** 12:37–14:37: L54 at 12:45, EXP 148.07M → 155.41M (+7.3M), tnl 2.05M, no flees, favor loved. Fights still pay 260k–554k at L54 (0.6× for L50 mobs, offset by fresh kinds after each kill-cap rotation: 13:15 home, back up by 13:25). No changes.

**Back on the dwarves (12-18).** 10:37–12:37: EXP 141.13M → 148.07M (+6.9M), tnl 809k at L53, no flees, favor loved. The 11:25 kill-cap ending scrolled it home; the watcher restarted it there at 11:28 with Vanisias Vengeance shut, it sailed at 11:31, and from 11:37 sixteen Ouranos fights paid 302k–589k each. No changes.

**A floor-weapon loop, and Vanisias Vengeance shut (12-18).** 08:37–10:37: only +135k (EXP 140.99M → 141.13M at L53, tnl 7.75M). The kill cap ended the Ouranos stay at 08:48; at home the 09:35 restart loaded the guards.json lines. A lookout kill on the ship Vanisias Vengeance (vengeance.are, reopened at L52; it docks on both sides) paid 135k at 09:04, so home counted as paying and the next sailing waited to 09:52. Then the stay explored the ship's newly opened rooms: blinded at 10:01 (857 → 429 hp), disarmed in #9619, and from 10:30 fetch_floor_weapon sent `get khopesh` 744 times in 7 minutes there. The khopesh was back in hand; note_floor_items kept re-reading the room's stale "An elven khopesh lies here." from its things. A failed fetch now drops that line from the room's things too (.pre-floorstale; a go_home.flag walked it home and it restarted at 10:38). The ship pays little at L53 (lookout L45 ~0.2x, crewmen kill-capped and disarming, captain L60 ~9,800 hp): config avoid_ranges #9611–9645 (.pre-novengeance), loaded when the watcher next sees it in a home room.

**L53; no fights beside the village guard (12-18).** 06:37–08:37: L53 at 08:31, EXP 135.80M → 140.99M (+5.19M), favor loved, alignment −1000. Pay per fight fell to 68k–150k for the most-killed kinds (killtrack repeats) while fresh ones still paid 370k–560k; the kill cap ended the stay at 07:39, the watcher restarted it at home (#2252) with .pre-noflyshop, and it was back up by 07:49. One flee (07:23, ~186k): it attacked the muffin villager in #31009, where the sentinel Dwarven Guard (L50, battleaxe ~65 a hit) stands; the guard joined once she died and it fled at 443/941 and read a scroll. The guard rates con 2 like the villagers, so strong_bystander passed it, and guard_here only knew spec_guard lines (guards.json). The dwarven guard lines and Tarlarin (L60, joins fights 1 in 8) are now in guards.json (backup in the scratchpad), so no fight starts in their rooms. Loads at the next home restart (watcher armed).

**L52 in Ouranos; no flying-scroll top-up trips (12-18).** 04:37–06:37: L52 at 05:37, EXP 127.55M → 135.80M (+8.25M), no flees, favor loved. 21 dwarf fights; pay fell from ~500k to ~290–370k (L52 is 0.8× for L50 mobs, and repeats count against each kind). The 30-minute shopping trip went down for a scroll of flying every time (05:00, 05:30, 06:01): WANTS keeps 3 and every climb used one. Now in a rest_here_areas area with one or more in hand the flying shortfall is ignored (.pre-noflyshop); they're topped up whenever the bot is down anyway. Loads at the next home restart (watcher armed; the stay runs to ~10:13 at most).

**Ouranos pays: tnl 10.23M → 5.10M in two hours (12-18).** 02:37–04:37 at L51, no flees: the link reopened at 03:15 (the shopping trip had bought three flying scrolls at 02:38), and nine dwarf fights paid 448k–703k each (~5.1M), 60–200 hp a fight. Between respawns it rests in the village (03:31–03:55 at full hp). Two trips down: 03:55 a scroll home for "no food known" from #31020, though the village grocer (#31038) sells 1 cp bananas and apples (bought there at 04:29), and 04:30 the 30-minute shopping trip for flying scrolls (WANTS 3); each costs ~16 cp and a few minutes. Alignment reached −1000 (a Half-Troll's Min_Align is −1000; the gap to +1000 keeps the ×1.25 bonus). Favor loved. No changes.

**Ouranos' Dulhan village is the new ground; ambushes don't count as a dead child (12-18).** 22:37–00:37: the khopesh (181 cp) was bought and wielded at 23:17 (swapped for the elven longsword by the swap fix), but tnl went 10.56M → 10.75M: one flee.
- **The flee:** at 22:57 three ravens jumped the bot outside the evil cabin (#2769, home side) during an alignment hunt. #2769 is a stale good_rooms entry, so `defender` held, the first raven died to one blow, and kid_dead (the "child is dead, leave now" rule) fled at 912/979: 186k xp and favor for 0-xp mobs. kid_dead now needs `line`, a fight we chose (.pre-ambushkid).
- **Why gear wasn't enough at L51:** skills.c check_parry/check_dodge give an NPC with DFND_PARRY/DFND_DODGE min(60, 2×level) + its level − ours each, with no hitroll term. Willowland's militiamen and knights and the Sands lamia have both flags (that was the "nearly every blow parried"). The mob defenses field (8th number of the hitroll/damroll line) shows the Ouranos dwarves (#31006–31011, L50, 5,275 hp, 5d8+25, AC −30) have neither, nor do most Sands dragons and hatori.
- **Ouranos (next_ground.md #2):** five L50 +1000 earners, ~560k each (worth 500k × 0.9 × 1.25 opposite-alignment bonus). align_compute moves the killer *away* from the victim (fight.c: align = ours − theirs, then ours + (align+500)/4 below −500), so each dwarf kill lowers alignment by ~125, which a Half-Troll (races/Half-Troll.race Max_Align 250) wants. (The dod-skill-mechanics note had this backwards.) No mob in ouranos.are is ACT_AGGRESSIVE, #31008/#31040 are NO_MOB, no death rooms.
- **Changes:** take_link handles `fly <dir>` links (fetch and recite the scroll of flying WANTS keeps, then move; .pre-flylink). config: bribe_links #16928 `fly up` → #31000; avoid_ranges #31039–31399 (the city: L60–100 spec_guard guards, casters) and #4000–4099 (Raylith off #31003 ne: 0-xp L30–40 mobs and falling-ice progs, 100 a hit: entry #4020/#4023/#4030, rand 30% at #4034; it took 979 → 438 hp and destroyed the held gem of the tribesmen); prey_lines add the five dwarves' room lines, prey_lines_hp 0.95 (fights from full hp); hunt_areas starts with Cloud City of Ouranos; rest_here_areas ["Cloud City of Ouranos"] makes rest() sleep in the village instead of walking 22 steps down to a healer (each trip down costs a 16 cp flying scroll back; .pre-resthere). Backup config.json.pre-ouranos.
- **First visit:** 00:48 flew up from #16928, mapped Raylith (the ice) and the village and its shops by 01:01, killed the dwarven boy, then walked down to a healer at 634/927. A go_home.flag walked it home and it restarted at 01:15 with dry_stays cleared, so it sails back with everything loaded.
- **Keywords:** the grind never went back: all five earners' lines were cached with kw "". mob_keyword's check that the consider subject shares a word with the room line fails for them ("A Dwarven Villager" against "This woman dwarf carries muffins"). config line_keywords maps a room-line regex to a keyword (blacksmith, villager, cook, drunk), used ahead of the cache (.pre-linekw); a restart hook keyed the five cached lines.
- **First earner:** 02:04 the Dwarven Blacksmith: **516,952 xp in 30 s for 128 hp** (914 → 786). Then the grind walked 28 steps down to mainland mobs (hp under prey_lines_hp 0.95). Now: prey_lines_hp 0.75; in a rest_here_areas area that paid within the hour, grind() hunts only inside it, rests there under 95% and walks its rooms for respawns (.pre-stayup); WANTS keeps 3 scrolls of flying; a missing scroll at the link shops at once and retries in 10 minutes, not an hour (.pre-flyshop, loads at the next restart). At 02:13 it reached #16928 with no scroll; the 30-minute shopping trip buys them and the link reopens by 03:13.
- Alignment: ogres near home took it to −466 at 02:06; dwarf kills push it further evil (/20 outside ±350), which a Half-Troll allows, and the gap to +1000 keeps the ×1.25 opposite-alignment bonus.

**No sailing after two stays that never paid (12-17).** 20:37–22:37: tnl still 10.56M at L51, no flees. Home paid nothing, so at 21:19 the bot paid the 50 cp fare for another mainland stay (the fifth today; the last four ended "under 30000 xp" without one paying kill), leaving 6 cp. Its gear trips to Mistwood then found too little for the khopesh (181 cp + 100 SHOP_RESERVE), three times. Fix (.pre-drystays): a stay that ends "under" with mainland_paid_at never moved past stay_start counts in state dry_stays (any other ending resets it); at DRY_STAYS (2) mainland_rest() returns DRY_STAYS_REST (12 h). gear_trip still sails for itself when the coin is there. The restart hook seeds dry_stays = 2; it waits for home (the bot is on the mainland).

**The swap fix works; hitroll doesn't beat parries (12-17).** 18:37–20:37: the server came back at 18:56 (the bot was on the mainland), the stay ended at 19:14 with no xp, and the bot scrolled home; the watcher restarted it there at 19:14 with .pre-swapfix and the gorget and khopesh off gear_bought. At 19:52 it bought the elven chain gorget again and wore it over a plate gorget, which identify then ruled out. `worth`: hitroll 46, damroll 40 (about 30 / 23 this morning). The khopesh (181 cp) waits for coin: 123 cp on hand, bank 0, earned from townsfolk at home. skills.c check_parry/check_dodge give an NPC min(60, 2×level) + its level − ours, with no hitroll term, so the gear raises damage per landed blow, not how many land. The shut grounds (Sands, Willowland) stay shut until the khopesh is wielded, then one gets a test window.

**Bought gear was sacrificed: the swap and the full-pack drop (12-17).** 16:37–18:37: tnl still 10.56M at L51; the server reset the link at 17:53 and refused connections from then on. 17:19 the leggings went on (swapped for the corduroy pants), but both remaining buys were lost, and with them the last 345 cp (bank 0).
- **The khopesh:** `compare` said "looks better than an elven longsword", but identify's verdict "better" replaced that text with a bare "looks better", so `worse` was None. `wear khopesh` answered "You cannot dual wield while holding a shield!", no swap was tried, and with the pack at 11/12 the `n >= cap - 1` rule dropped and sacrificed it.
- **The gorget:** its `compare` reply came back one command late (the inventory listing came instead), so c had no verdict and the same full-pack rule dropped it ("looks better than a plate gorget" arrived with the drop).
- **Fix (.pre-swapfix):** with no "than X", a wear failure ("cannot dual wield", "already wear", "won't fit") now picks what to take off with swap_out(): the wielded weapon, or the lowest gear_score item worn in that slot. "already wear" (two neck items, both fingers, both ears) now triggers the swap too. An item rated better that still didn't go on is put in the bag, never dropped. The restart hook takes the gorget and khopesh off gear_bought so gear_trip buys them again once the coin is there. Restart waits for home (the bot was on the mainland when the server went down).

**Mistwood's elven gear added to gear_buy (12-17).** 14:37–16:37: tdod.org went silent at ~14:20 and refused connections until 15:42; the bot reconnected by itself (on the mainland), its stay ran out at 16:05 with no xp, and it scrolled home. tnl stayed 10.56M at L51.
- **Why:** at L51 the wall is gear (mobs dodge or parry ~55% of swings). A scan of the area files (#OBJECTS/#MOBILES/#RESETS) for gear that open, mapped mobs carry found little the bot can take: Klethor's ring of darkness (+4/+4, 125 hp) is purged by his death_prog unless the killer holds quest 2097152, and the best boss drops are in unmapped L44–50 areas. But Mistwood's own shops, already in state["shops"] (#90825 armourer, #90824 weaponsmith), sell hitroll/damroll pieces that were never in gear_buy, while the bot wore plain steel gauntlets, a steel visor, plate gorgets and worn-out plate sleeves.
- **Change:** config gear_buy now ends with an elven khopesh (31d2, average 46.5, +5/+5, slash, so long blades at 95%; it wields a 16d3 elven longsword, average 32), a pair of elven gauntlets (+4/+5), an elven visor (+3/+4), an elven bracer (+3/+4, +2 dex), elven chainmail sleeves and leggings (AC 12, −15/−16 AC) and an elven chain gorget, about 1,190 cp against ~2,040 cp held. The khopesh is the last weapon in the list, so gear_todo's rebuy rule keeps it as the one to wield. Backup config.json.pre-elvenbuy. Restarted at home (#2281).
- **Result:** 16:47–16:48 it bought and wore the gauntlets, visor, bracer and sleeves (plate sleeves dropped) and bought the leggings; `worth` went from hitroll ~30 / damroll ~23 to 31 / 36. It ran out of coin (71 cp left), so the khopesh and gorget wait for a later gear trip (601 cp in the bank).

**Willowland shut: the bot can't beat its mobs at L51 (12-17).** 08:37–10:37: −837k and four flees near death.
- **What happened:** with prey_lines it attacked an elite militiaman at 09:37 (839/890) and fled at 309 without the kill: whip and kicks, and nearly every blow parried. Weredogs (L35, 0 xp, pounce on entry, "I can hunt you down") took it 796 → 132 (#10025) and 847 → 264 (#9997). Over the last ~550 swings in session.log, about 300 were dodged or parried.
- **Not the weapon:** the blackened longsword that replaced the lost elven one is no worse (4d8 +4/+4 against 3d11 +3/+3 +2 dex). The armour is from L27–31 areas (gear_level), and L46+ mobs out-defend the bot.
- **Shut:** Willowland goes in avoid_ranges (#9995–10299, until 99), first_areas is empty and Willowland is out of hunt_areas (config.json.pre-nowillow). The Sands stay shut, since they ran at a net loss at L51.
- **Double scroll:** every Willowland flee read a scroll at once and then a second one in Blackmoor ("fled, and it will hunt us"). That branch now skips when recalled_at is later than last_flee (dodbot.py.pre-nowillow).
- **Restart:** at home 10:39 (PID 1545434).
- **Open question:** no ground found so far pays at L51 with this gear. Better armour and weapons, or a much easier earner, is the next thing to work on.

**Willowland's earners were never prey (12-17).** 06:37–08:37: −178k. Five crossings by Tredric, but every Willowland "win" was a weredog (0 xp, ~400 hp), each followed by the scroll home under 80%. The stay ended dry at 08:24.
- **Ratings:** consider rated the elite militiamen "exp −3, str 3" (much less experienced but much stronger). prey_ok drops that profile unless the kind has paid before, and the unit commander (con 2) sat two levels above kill_level.
- **Forced prey:** config prey_lines is a regex for their standing room lines that makes them prey from prey_lines_hp (85%) without the rating rules. Speech, tells and a kind with deaths are excluded (dodbot.py.pre-preylines).
- **Crowd count:** home kills had taken alignment to +48. Vahlkarians attack anyone not evil on entry ("Unbeliever!!! Infidel!!!!", greet_prog `isevil`). In #10080 one militiaman's yell and emote lines counted as "2 mobs here", so the bot fled at once. The crowd count now skips speech, tells and lines naming the bot.
- **Restart:** at home 08:40 (PID 1521759).

**Willowland was outside the stay fence (12-17).** 04:37–06:37: −367k by the score line. The 05:00 server restart came while it was blind, and the 04:17 flee may not have been in the 04:37 score yet. The home restart at 05:22 loaded first_areas=["Willowland"], but the stay still patrolled the Orborlon tunnels and Arravale and ended dry at 06:18. The cause: returnable(), which sets the stay fence, walks back to Blackmoor's fountain over plain exits only, so rooms whose way back is Bareb's ship were outside it. Now it follows bribe_links too (dodbot.py.pre-linkfence), and 47 of the 59 Willowland rooms are returnable. The 04:17 flee had also quarantined 7 village rooms (#10078–10082, #10087, #10089) to L52 for good. A restart hook (reset_village.py) put them back to 0, since the lodges that caused it are closed now. first_areas_max_align is 200, not 100: home kills took alignment from −1000 to −474 in half an hour, and Willowland's earners are alignment 0, so killing them can't push the bot toward good. Restarts at home: 06:38 and 06:52.
- **Weapon lost:** in the lodge fight the elven longsword was disarmed and not recovered ("I see no longsword here"). Regear took a blackened longsword from Blackmoor's ogres.

**Willowland's first run: the Tierraslean lodge, and the hunt order (12-17).** 02:37–04:37: +37k.
- **Hunt order:** after the first rest, Willowland was patrolled after the paid areas (the Orborlon tunnels). The bot went back by Bareb at 03:20 and patrolled the tunnels until the stay ended for low pay at 04:06.
- **The lodge:** back across at 04:07, it entered the South Lodge #10083 at 740/903. The Tierraslean militiaman's entry prog attacked it: a feebleness curse, a disarm, ~100 a round, and blindness for 683 ticks. It fled at 85/847, and the scroll it reached for wasn't there ("You do not have that scroll"). It then rested blind at #10087.
- **Fixes, loading at the next restart at home:**
  - #10079 south is closed and #10083–10084 are added to avoid_ranges (config.json.pre-willow2).
  - first_areas is now ["Willowland"], so it comes before the paid areas, isn't entered without a scroll of return, and gets the Sands' hurt rules (the scroll home under 80% after a win, the crowd flee). first_areas_max_align is 100, because the earners there are alignment 0.
  - attackable() skips speech lines (SPEECH_LINE, dodbot.py.pre-speech). At 04:07 'a seamstress girl says, "..."' in Elaevyan, where spec_guard town guards patrol, drew 16 "kill seamstress" commands.
- **Getting it home:** flag_when_healed.sh in the scratchpad sets go_home.flag once no blind line has been logged for 12 minutes and hp is at least 85%. restart_home_hook then restarts the bot at home.

**To Willowland by Tredric's ship (12-17).** 00:37–02:37: −1.36M at L51 (11 flees). The Sands are shut: first_areas is empty and avoid_ranges holds #6300–6453 until 99 (config.json.pre-nosands). Code (dodbot.py.pre-bribelinks):
- config bribe_links ({room, cmd, to}) adds command steps to path_to. A link whose far side isn't mapped yet counts as an unexplored exit in frontier(), so exploring crosses it. move() sends a non-direction step through take_link, which gives the coin and re-localizes; a refusal blocks the link for an hour.
- config closed_exits {room: [dirs]}, applied in apply_avoid when a room is first seen, blocks exits at level 10^6. escape_pocket never retries them.

Config (config.json.pre-willow) holds the two links ("give 1 cp tredric" at #17031 → #1931, "give 1 cp bareb" at #1931 → #17031) and a 92-room whitelist built from elaevyan/shadowwood/willow.are: the 33-move route plus the camp and village loop, with 40 exits leaving it closed and 28 avoid ranges over every other vnum in those three files. The whitelist has no death traps in it or next to it (#10054 and #10130 are the area's only two), and it connects both ways. hunt_areas now starts with Willowland. Restart at home 02:45. At 02:52 the bribe worked ("You give Tredric a coin" → #1931 Northern Docks of Elaevyan), and the bot explored the route exactly, reaching the Crossroads at 02:54. At #10042 weredogs (L35, 0 xp at L51; entry_prog pounces on players; up to 12–15 roam, spawning at #10043 on the loop among other rooms) took it from 852 to 401 hp for two kills. Watch whether they eat the loop's profit.

**The Sands stop paying at L51; next ground is Willowland (12-17).** 22:37–00:37: −346k (5 flees, 3 of them lamias). Since L51 (20:06) paid fights earned ~1.63M and 9 flees cost ~1.67M, so the Sands are now net zero. A survey of the area files (next_ground.md, in this directory) found the "nexus-only" note wrong. Tredric on Blackmoor Pier (#17031, mapped) has a bribe_prog: give 1 cp and he transfers you to Elaevyan docks #1931 (checked in blackmoor.are), and Bareb there sails back. From #1931 it is 33 moves through Elaevyan and Shadow Wood (shadowwood.are, L5–10) into Willowland (willow.are, low_hard 0; transylvania.are shares its vnums but isn't in area.lst). Willowland's Vahlkarian camp and village loop has sentinel earners, each alone in its room: Sorsha L56 (#10071), a unit commander L50 (#10081) and 7 elite militiamen L46 (3,400–4,100 hp). The aggressive mobs are penned in the castles. To do: a portal-style exit for the bribe in path_to and walk, fences shutting the castles, the death traps (#10054, #10130), #10085 and #10086 (Tierraslean, attack evil on entry) and Megan's tent, then one supervised loop. Runner-up: Ouranos' Dulhan dwarves (fly up from #16928), five L50 unarmed dwarves.

**Crowds that form mid-fight, and no potion before the flee (12-16).** 20:37–22:37 at L51: +245k only. Two fights against two Sands mobs at once went badly. At 21:43 a greater hatori joined a troll fight. The crowd rule (leave at crowd_flee_hp) looked only at the room as the fight began, so the bot finished the troll (5,681 xp) and fought the hatori to 295/852, then fled twice (~355k). At 22:35 a sandstorm moved it into a troll and a greater hatori (~120 a round). It fought from 757 to 522 under the 60% default, tried a vial at 391 ("knocked from your hand"), and fled at 296. Now the text handler records which mobs hit the bot (HIT_BY_RE, names of 4 words at most so consider output doesn't match). Two hitters within 8 s in a first_areas area make a crowd at any point in the fight. When leaving is due (crowd, hunter or guard), the bot flees before it quaffs while hp is over 1.5 worst rounds, and config crowd_flee_hp is now 0.8 (was the 0.6 default). The old version is saved as dodbot.py.pre-crowdjoin; this loads at the next restart at home.

**No resting in rooms shut after a flee (12-16).** 16:37–18:37: tnl 1.41M → 908k (+500k), 4 flees. At 18:00 a lamia attack at #6451 shut 6 rooms around it for 20 minutes. At 18:04 a sandstorm moved the bot into #6451 itself on its patrol (it meant to reach #6449), and with nothing left to hunt it rested there. The lamia came back at 18:07: a second flee, about 178k. Resting elsewhere in the Sands pays (since 12-15, 7 attackers fought and won, 2 fled), so idle rests there stay. Now the bot first walks out of any room still shut after a flee (dodbot.py.pre-shutrest, loaded at the next restart at home).

**A stray go_home.flag held the bot home (12-16).** 08:37–10:37: tnl 4.36M → 3.62M (+745k, mostly 08:37–09:26, with a 345k Sands fight). For the 09:10 restart the old 10-second flag_at_square.sh was replaced by one that follows the session log, but the old copy kept running (the wrong PID of the pair was killed). It set go_home.flag again at 09:21 with no restart watcher waiting, so the bot walked home at 09:26 and held there until the flag was removed at 10:38: 72 minutes lost. Now the bot removes a go_home.flag more than 30 minutes old (dodbot.py.pre-staleflag, loaded at the next restart), and flag_at_square.sh sets the flag only while a restart_home_hook watcher is running.

**The step away goes two moves from the fight (12-16).** 02:37–04:37: +1.35M, no flees. 04:37–06:37: +266k. 06:37–08:37: +350k (tnl 4.71M → 4.36M at L50). Twice a scroll was read in combat after flee and step-away: 06:10 (a desert troll) and 08:24 (a yellow dragon, "Alas, we meet again"), both "You failed! You lose 367550 exps". Each move sets WAIT_STATE of the sector's move cost (act_move.c; desert 6 pulses), so the recite runs ~3 s after the flee. Both attackers came "from the north", not through the flee room. In all four caught or failed step-aways on 12-15/16 the step went to a room on the fight room's exits (#6428→#6441→#6442, #6415→#6316→#6315, #6399→#6412→#6398, #6360→#6327→#6361), so one hunter move reached the bot. step_away now prefers a room that is not on the fight room's exits and has no exit back to it (the desert's mapped exits aren't always two-way). Such a room exists for 905 of 950 fight/flee pairs in the Sands. A hunter then needs two moves, with its 2 × PULSE_VIOLENCE wait between them (dodbot.py.pre-farstep).

**fight_loop's scroll now ends the visit too (12-16).** 22:37–00:37: +1.03M (tnl 6.98M → 5.95M), 2 flees, no change. 00:37–02:37: −380k (tnl 5.95M → 6.33M at L50). Three lamia meetings at 01:15, 01:17 and 01:21 each cost one flee and a clean scroll home, yet the stay ended "3 flees" and rested 45 minutes (01:21–02:09). The scroll read at once after a flee (fight_loop) called `recite` directly, so it skipped recite_return's bookkeeping: the per-visit flee reset, the used scroll in self.inv, and recalled_at. That bookkeeping is now scroll_landed(), called from both (dodbot.py.pre-fleescroll).

**The lamia's worst window, and why fighting it doesn't pay (12-15).** 18:37–20:37: tnl 7.06M → 8.04M at L50 (−980k). The 45-minute rest let the bot sail at 18:39 instead of 20:15. Sands fights paid ~790k, but 10 flees (179k each) cost ~1.8M: 9 were the lamia over 7 meetings (18:57 three flees, 20:11 two), and 1 was a brown dragon with a troll. From the source: the lamia's "Alas, we meet again" / "lunges at you from out of nowhere" is found_prey from is_hating. Hate lasts until it dies, so it attacks in the same burst as the room text, with no window for a scroll. Hunting stops at the area's edge (find_first_step returns BFS_NO_PATH across areas), so the meetings are its roaming. Fighting it doesn't pay at L50: damage xp (fight.c, 0.85 × kill xp × dam / max_hit) gave ~99k for ~80% of it at 17:00, so a full kill is worth ~170k, about one flee. The step-away after a flee is caught 20 times in 63 (flee lag). Reading the scroll at once instead would risk a recall from combat (~530k expected), so it stays. No code change. The Sands now pay mostly from yellow dragons (0.6×); trolls give 0.2× and manscorpions/lesser hatori 0. Bank 2,426 cp; 20 scrolls bought, 19 read.

**The lamia always fled, even buffed; no 3-hour rest after a flees ending (12-15).** 16:37–18:37: tnl 6.59M → 7.06M at L50 (−470k). The stale-count restart went in at 16:48. At 17:00 the lamia met the bot at 871/841 (warmup lifts hp over the shown max), so `flee_mobs_hp` 1.01 × max didn't fire and it fought: 871 → 330 while the lamia reached "leaking guts". Then a desert troll arrived and hit 40–70 a round, and the flee came at 154/835. It was caught twice (61/841), and the scroll landed it at Blackmoor. "Hunted while nearly dead" then read two more scrolls and prayed once, all at Blackmoor. At 17:15 a second lamia meeting brought the visit to 3 flees, and the stay ended with the 3-hour MAINLAND_REST: it idled at home until the 18:38 restart, though favor stayed loved. Changes (dodbot.py.pre-buffedlamia):
- `flee_mobs_hp` ≥ 1 now means always flee, whatever the hp.
- A scroll or prayer that lands the bot sets recalled_at; "hunted while nearly dead" fires only if an attack came after it (a hunt ends at the area's edge).
- A "flees" ending at L40+ with favor not low rests MAINLAND_DRY_REST (45 min); favor_low() still holds the trip back by itself.

**Scroll counts kept true (12-15).** 14:37–16:37: L50 at 14:41; ~1.6M earned (Sands fights 33k–423k at L50, so the level-50 pay cut is mild), tnl now 6.59M. Flees: 14:41 (284/841, caught, then won), 15:29 and 16:24 (the lamia, 179k each at L50, clean scrolls). At 16:09 the bot won at 597/891 in the Sands with no scroll ("You do not have that scroll") and rested inside the desert for 7 minutes. The under-2 shopping gate hadn't fired at Blackmoor after the 16:04 scroll, because the counts were stale: fetch() took a scroll from the bag without re-reading the bag, and a recite never took the read scroll off self.inv, so have() still saw 2. fetch() now re-reads the bag after taking from it, and a successful recite removes one scroll from self.inv (used_one; dodbot.py.pre-stalecount).

**Never into the Sands without a scroll (12-15).** 10:37–12:37: +433k (tnl 1.80M → 1.37M at L49). Five flees (~1.06M): the lamia at 12:12 (two), the 2-mob rule at 11:39, one at 11:57, and 11:17. The 11:17 one came from running dry: landing at Blackmoor each visit, the 4 scrolls bought at 10:47 went in 19 minutes, and shopping_trip waits 30 minutes, so the bot walked into the Sands with none. After a win at 575/924 it rested in a Sands room, woke thirsty, walked toward water 57 steps away, and was attacked (545 hp). Now, under 2 scrolls on the mainland and outside a first_areas area, shopping_trip runs at once, at most every 2 minutes (dodbot.py.pre-scrollgate). Restart: flag_at_square.sh touches go_home.flag when the bot reaches Blackmoor Square, and the watcher restarts it at home.

**Recall point lost in a server restart (12-15).** 04:37–06:37: +757k (tnl 4.58M → 3.82M at L49), no flees; the 04:41 go_home restart restocked the scrolls (6 bought). The server restarted at 05:00 ("Connection refused"), and from then on every scroll landed at the Magical Room: the pfile came back older than the `recall 2`, though save.c does save "Recall". state recall_point_set still said 2, so the bot never sent it again, and each visit paid the 50 cp fare (5 voyages). Now every login, and any scroll that lands at #1730, clears recall_point_set, so `recall 2` goes out again (dodbot.py.pre-recallagain).

**Spare lights into the bag (12-15).** 02:37–04:37: +1.1M (tnl 5.68M → 4.58M at L49); one lamia flee (03:28, clean). Lanterns now restock (7 bought). But at 04:29 three hooded lanterns and two black keys filled the inventory (8/8), and three of four return scrolls couldn't be bought: "You can't carry that many items". The bot was down to one scroll. stow() now bags spare lights as well as scrolls (dodbot.py.pre-stowlights).

**Spare lanterns (12-15).** 00:39–02:37: +973k (tnl 6.65M → 5.68M at L49), the best two hours in days. With no voyage per visit, 12 Sands fights paid 32k–433k. Flees: 01:08 (a double, then a retreat and the quick scroll at 300/880) and 01:29 (the lamia at 891/924, a clean scroll). Lanterns burn out ~every 30 minutes ("light from the bag" 5 times in 2 h). The lasting eye of Hilorex comes from the home chest, which the Blackmoor recall rarely passes. Lanterns are now in WANTS (keep 4, Blackmoor #16946 at 3 cp), bought on the 30-minute shopping trip (dodbot.py.pre-lanterns). Burnt-out lights vanish, so the count stays true.

**Blackmoor recall working; a step away in the dark (12-15).** 22:37–00:37: tnl 6.88M → 6.65M (+225k net; fights paid ~844k). From the 22:58 restart, `recall 2` took ("Recall set to Blackmoor Square."). Every Sands scroll then landed at Blackmoor Square and the bot rested at the Cathedral Altar (11 steps), with no voyage; favor reached loved (2500). The 23:48 kill-cap ending walked home and sailed back, as designed. Loss at 23:34: a yellow dragon's breath burned up the eye of Hilorex, the flee from #6379 landed in the dark ("It is pitch black ..."), step_away found no Exits line and didn't step, and the dragon followed into the recite: "You recall from combat!" (−705,700). step_away now falls back to the mapped exits of the prompt's room (dodbot.py.pre-darkstep). First restart through go_home.flag at 00:39: walked 12 steps home from Blackmoor, watcher restart, hook rm_flag.py removed the flag.

**Recall to Blackmoor: no fare per visit (12-14).** 20:50–22:37: a clean window, no flees; the scroll-before-inventory rule fired after every win (509–606 hp). Favor honored → cherished (2122). The bank kept falling (3,997 cp): each visit cost 73 cp against ~15 cp dropped. The source has a mortal command for it: `recall` (player.c do_setrecall, level 0) sets the recall point to 1 Hilorex (#1730) or 2 Blackmoor Square (#16928). Config recall_point 2 makes the bot send `recall 2` once. A scroll then lands at Blackmoor, 57 steps from #6300, with the Cathedral Altar healer (#16939) 11 steps away: no 50 cp fare and no ~5-minute crossing per visit. Since a stay no longer ends at each scroll, a successful recite resets the stay's flee count, so MAINLAND_FLEES still means 3 flees in one visit. Blackmoor → home is a free one-way walk (#16835 west → #1716): `touch go_home.flag` walks the bot home and holds it there for a restart; delete the flag after (dodbot.py.pre-recallbmoor).

**Death 76: two trolls at once; the Sands reopened (12-14).** At 20:41 the bot walked into #6433 at 825/880 with two desert trolls standing there. Both attacked, the first died at 252 (the finish-foe exception), and step()'s routine who/save/score/worth ran before any scroll. The second troll then hunted it through three flees (−635k) to death 76. Favor went from loved (2500) to honored (1900) with the corpse supplication, and close_deadly_area shut #6300–6499 until L61 ("reopened too soon"). Fixes: fight_loop counts the mobs in a first_areas room at the fight's start, and with 2 or more it flees at 60% (config crowd_flee_hp) and reads the scroll at once, like a guard (dodbot.py.pre-crowdflee). The quick-scroll fix from 20:37 covers the housekeeping. Hook reopen_sands.py dropped the L61 auto_avoid entry and set the 150 Sands rooms back to danger 45 (backups *.pre-reopensands). The two-deaths-in-6-hours closure still stands guard.

**The scroll before the inventory (12-14).** 18:37–20:37: −98k net (tnl 6.76M → 6.86M at L49), though fights paid ~790k. At 19:56 a yellow dragon fight (376k) ended at 502/924 in #6322. The bot then spent ~4 s on a looted ring (look, equipment, inventory, compare, drop, sacrifice, save, title), an aggressive desert troll came in, the bot fled (211k) and stepped one room, and another troll arriving from the west caught the recite: "You recall from combat! You lose 705700 exps." A lamia flee at 20:14 cost another 211k. After a win in a first_areas area below 80% hp the bot now reads the scroll at once and tidies the inventory at home (dodbot.py.pre-quickscroll).

**Back after the outage; the Sands cost more than they pay in coin (12-14).** tdod.org was unreachable ("No route to host") from 12-13 23:06 to 12-14 17:05 (1,086 min); the stay clocks moved on by that much at login. 17:05–18:37: +312k (tnl 7.07M → 6.76M at L49), one lamia meeting at 18:01 (two flees, the step away caught once). Money: the bank fell from 9,214 cp (12-12 03:23) to 4,259 cp, about 150 cp per hour played. Each Sands visit costs 73 cp (50 cp fare, 23 cp scroll); a desert troll drops ~49 cp and a yellow dragon ~27, the rest nothing. Walking out to #1099 instead of the scroll would fit only 12 of 81 scrolls (within 3 steps at ≥55% hp), so that saves too little for the risk. About a day of Sands visits is left in the bank.

**L49, and no practice walk out of the Sands (12-13).** 20:37–22:37: L49 at 22:08 (+~1.3M to the level; tnl now 6.93M). No flees. The level-up came mid-patrol in the Sands, and step()'s practice branch walked it 64 steps through the desert and the tunnels to Blackmoor's skills master, arriving at 423/869. It now waits while in a first_areas area; the scroll home lands near Oleidon (dodbot.py.pre-practicesands). At L49 the Sands pay less: xp_compute gives manscorpions and lesser hatori (L40) 0.1x, trolls and dragonnes (L42) 0.3x, the yellow dragon 0.7x. Aaralae Chateau (aaralae.are, #RANGES 42–62, low_hard 0) is no easy step: its aggressive mobs include Lord Tyran (L61, ~10,000 hp), a spirit guardian (L62), an albino dragon (L60) and Tamwichian knights (L52, ~5,500 hp).

**No resting walks into the Sands (12-13).** 16:37–18:37: −86k net (tnl 944k → 1.06M). The helm loop ran until the stay's no-pay rule sent the bot home at 17:42. The watcher restarted it there, and the hook cleared 5,446 helm tries. The helm then sold at 263 cp at 17:48, so the stale price was not the cause of the 16:28 refusals; why 363 cp was refused is unclear. A gear trip during the 45-minute dry-stay rest left the bot on the mainland with no stay to run, and it patrolled Mistwood for 0 xp until 18:28. At 18:37 it reached #1099 at 552/815 (68%). The entry rule asked rest() to heal, and rest() found a "safe" room 7 steps away, north through the Sands. In #6446 a yellow dragon and then the lamia met it: a flee (203k), a clean scroll home. rest() now drops any haven path that enters a first_areas area from outside one (dodbot.py.pre-restsands). Restarted at home 18:38.

**A gear-counter loop (12-13).** 14:37–16:37: +996k (tnl 1.94M → 944k at L48), no flees. Then from 16:28 the bot stood at the elven armourer (#90825) asking for the helm of valor 670 times in 9 minutes: "You can't afford to buy a helm of valor." The head slot is empty, so gear_todo's again() (a rebuy for an empty slot) wanted the helm. That rule ignores gear_bought, so "giving up" (which only added to gear_bought) changed nothing, and gear_trip returned True each time with no wait. The 263 cp price was read at L41; shops.c get_cost scales the price up with level and with low charisma (10), so 363 cp was no longer enough. Now a "can't afford" re-reads `list` for the price and waits ID_GAP, so the next trip withdraws enough. A give-up stamps gear_rebuy (a 6-hour hold), and tries reset on a buy or a give-up (dodbot.py.pre-gearloop). The restart waited for home; hook reset_gear_tries.py cleared the helm's 697 tries.

**The lamia's toll, and the next hunting ground (12-13).** 08:37–10:37: +229k (tnl 4.13M → 3.90M). Two lamia flees (09:04 near #6300, 10:17) took 406k of ~560k paid. From the source (fight.c, track.c): any non-sentinel mob the bot damages hunts it, but find_first_step gives up at the area's edge, so the scroll home ends every pursuit. The lamia meetings are its roaming (act 97: aggressive, stay_area).
Survey of the next hunting ground, from area.lst and #RANGES. The game refuses entry below an area's low_hard_range ("not ready to go down that path"). Willowland, the Hill Giants' Steading, the Fire Giant hall, the Vampyres' theatre, Lilith, the Abattoir, Seven Holy Places and the Gnoll caverns are all unreachable at L48, because every route passes through the nexus (low_hard 85). Underdark and Ryck aren't loaded. Scourge of Time (hard 0–100) is 6 steps away: fly up from Blackmoor Square (#16928, "You'd need to fly"; scrolls of flying are in the bag), through Ouranos' stairway (#31000–31003) and Raylith (#4000). It has few earners (fate banshees L42–46, Rez L48), mostly at alignment −260, which would pull the bot toward good. Aaralae Chateau (median L49, 22 mobs at L46–58, 24 rooms mapped) is the next ground from ~L50. The Sands pay 0.2–0.6× by then: troll L42, yellow dragon L46.

**Entry rule working; the lamia's toll (12-13).** 02:37–04:37: +940k (tnl 6.66M → 5.72M at L48). The bot now rests at #1099 before entering the Sands ("resting before #6300", 4 times) and reads the scroll home below 80% inside. Both flees (03:45, 04:10) were the lamia meeting the bot at 77–93% hp; both were clean (step away, scroll). The lamia's toll is ~400k per 2 h. Scan is no answer: do_scan looks one direction per command and succeeds at skill % (17%), and the desert has 8 exits.

**The Sands entry rule after L48 (12-13).** 00:37–02:37: −55k net (tnl 6.60M → 6.66M). Sands fights paid ~743k. At 01:00 the bot walked on in the Sands at 684/906 into a yellow dragon (sandfire.are: 25d10+3250 hp, breath ~180). It fought to 489, a breath took it to 308, and it fled. The dragon followed it twice. After the step away the scroll went off just as the dragon arrived: "You recall from combat!" at 147 hp (−676,900). Two flees and that scroll cost ~1.08M. walk()'s rule (rest to 90% before rooms rated ≥ level − 2; in first_areas, read the scroll home below 80%) went quiet at L48, because the Sands' 45 is now under 46. first_areas rooms now count whatever their rating (dodbot.py.pre-sandsentry).

**A clean window, and the backups gzipped (12-13).** 22:37–00:37: +1.28M (tnl 7.88M → 6.60M at L48), with no flees. 11 Sands fights paid 23k–346k each, and every visit ended with the scroll home. On the 22:40 restart, hook unblock_ambient.py removed the false #16999 west block. Disk was down to 30 MB, from other projects' /tmp builds. The 136 `*.pre-*` backups older than a day, and logs/bot.log.1, are now gzipped in place (86 MB free).

**A scroll read in combat after the lamia, and a false block on the scroll shop's street (12-12).** 20:37–22:37: tnl 7.42M → 7.88M at L48, a net loss. Sands fights paid ~565k. At 22:13 a lamia (3,000 hp, aggressive, roams the Sands, hunts) attacked in #6391. The bot fled it. The step-away walked into a desert troll, and it fled again. Then "fled a guard: it follows" went to recite_return, which fled once more and read the scroll 0.6 s later; the lamia arrived first, and "You recall from combat!" cost 676,900. Three flees and that scroll cost ~1.29M in all. recite_return now takes step_away after its own flee and skips the scroll when caught (dodbot.py.pre-recitestep).
At 21:13 a lagged move in Blackmoor was answered only by "a small child arrives from the south.", and that line blocked #16999 west as a refusal until L53. The scroll shop walk failed, and the bot spent 21:13–21:44 with no scroll, so the Sands were off. walk() now ignores other mobs' arrivals and departures when deciding a move was refused. Hook unblock_ambient.py removes that block on the next restart at home.

**L48, and a sword lost while blind (12-12).** 18:37–20:37: L48 at 19:27, tnl 447k → 7.42M at L48 (about +1.10M earned before two flees, 2 × ~203k). Blind at 19:58, `equipment` listed the elven longsword as "something.", and that became self.weapon. At 20:02 a crewman on Vanisias Vengeance (#9635) disarmed it; the bot sent `get something`, and the fight went on bare-handed from 763 to 139 hp. It then slept in that room, fled a crewman at 20:07 and read the scroll. Gurg gave it a gleaming longsword (L1), and with that a Sands fight at 20:23 went down to 161/765: another flee. The fixes (dodbot.py.pre-blindsword):
- A blind "something." no longer replaces the weapon name. state `last_weapon` keeps it for the disarm pickup.
- If the pickup fails, the bot tries `get`/`wield` again once the fight is won.
- gear_todo buys the last gear_buy weapon again (every 6 h at most) when the hand holds something else. This is the elven longsword, #90824 in Mistwood, 164 cp.

**Sail at 75% hp (12-12).** 16:37–18:37 paid +660k (tnl 1.11M → 447k). There were no flees. The scroll-money fix worked: at 17:25 it bought 3 scrolls, withdrew 82 cp at Blackmoor's bank and bought a 4th. A stay from 16:32–17:11 without a scroll had already lost ~40 minutes. Each Sands visit is now one fight and a scroll home at ~60% hp, then ~8 minutes asleep at #1730 to reach the 90% sailing gate. The crossing is spent asleep anyway, and walk() rests to 90% at Blackmoor before the Sands. mainland_trip now sails at cfg `sail_hp` (0.75) (dodbot.py.pre-sailhp).

**Scroll money for the Sands sailing (12-12).** 14:37–16:37 paid +1.12M (tnl 2.23M → 1.11M). Sands fights paid 123k–460k each, with one clean flee at 14:48. Every visit sails with `keep=60`: the purse is topped up to fare + 60, so the bot lands with 60 cp. shopping_trip holds SHOP_RESERVE (100) back, so it could spend nothing. At 16:13 it bought 1 scroll, at 16:32 none, and the no-scroll gate shut the Sands. 9k cp sat in the bank. mainland_trip now keeps SHOP_RESERVE + 23 per missing scroll, and shopping_trip withdraws (Blackmoor's bank is by the shop) when scrolls are missing and the purse is under SHOP_RESERVE + 23 (dodbot.py.pre-scrollcash).

**No sleeping in the Sands (12-12).** 06:37–10:37 paid +2.5M (tnl 6.40M → 3.87M) on the post-death fixes: one Sands visit every ~20 minutes, with the shop on the way and the 20-minute shut after flees working. Two of the three flees from 08:37–10:37 started asleep. walk() rests to 90% before rooms rated ≥ level − 2, and the Sands are 45 = L47 − 2, so between 70% and 90% the bot lay down in place. At 09:08 (639/851) a yellow dragon found it asleep, and at 10:11 (659/845) a troll did. Both ended in flees (2 × 194,610). In a first_areas area that rule now reads the scroll home below 80% and otherwise walks on awake (dodbot.py.pre-sandssleep).

**Death 75 in the Sands, and the fixes (12-12).** 02:38–04:37: Sands fights paid ~1.1M, then at 04:15 the bot died in #6385 (favor loved → honored). The causes:
- **No scrolls of return.** The quick sailings (dodbot.py.pre-sailgap) never landed during the 30-minute `shopping_trip`, so the four bought at 01:57 were gone by 03:46 ("You do not have that scroll.").
- **No rooms shut after Sands flees.** retreat() walked back into the brown dragon's #6383 three times (316 → 273 → 169). Then the "safe room" walk was put off course and it lay down at 57 hp.
- **Breaking out of the fight when caught.** At 03:08 the step-away was caught by the hunting brown dragon three times (down to 76 hp). Breaking out of the fight loop ran the after-fight routine (equipment, compare, drop, sacrifice) while the dragon hit.

Changes (dodbot.py.pre-sandsdeath; config.json.pre-browndragon):
- A flee in a first_areas area shuts the room and its neighbours to L+1 for 20 minutes (`timed_shut`, the reopen list), then restores their ratings.
- The first_areas are off while no scroll of return is carried. After a sailing that worked, the shop trip runs at once if scrolls are short.
- Caught after a flee: the fight loop goes on, so the flee rules act next round.
- The brown dragon (L48, ~3,900 hp, acid breath ~165, hunts) is in `flee_mobs` and `avoid_mobs`.
- The death's "REOPENED TOO SOON" shut #6300–6499 until L59. The hook `reopen_sands75.py` drops that entry and resets the Sands rooms to 45 at the next home restart: the death came from the bugs above, not from the area.

**No 30-minute sailing hold after a voyage that worked (12-12).** 00:37–02:37 paid +646k net. The step-away worked (01:42, "stepped northeast … after the flee"), with no scroll read in combat. At L47 a Sands visit is one fight (120k–245k) and a scroll home below 70%, so the round trip sets the pace. 01:08 scroll, 01:16 healed, then 17 minutes of 0-xp home-isle patrol until 01:33. mainland_trip held off 30 minutes after any try (`last_mainland_try`), including the 01:00 sailing that worked. The hold is now cleared after a successful voyage, so it only spaces out failed tries (dodbot.py.pre-sailgap). Explored alternatives at L47: Aaralae Chateau is mostly L55–62; the L44–56 areas in the area files (Willowland, Underdark, Fire Giant hall…) aren't on the bot's map.

**One step away before the scroll; flee waits for its outcome (12-12).** 22:38–00:37 lost another ~343k: 3 Sands fights paid 765k, and two lamia encounters took ~1.04M. At 00:08 the first flee's read stopped at the round's prompt, before "You flee head over heels…", so the bot didn't count it as a flee and no scroll was read. It then spent 6 s on considers until the lamia caught it again. After the second flee the lamia arrived before the scroll: "You recall from combat! You lose 648700 exps" (21:27 too). update.c: a hunting mob moves on the mobile pulse (4 s), then waits 2 × PULSE_VIOLENCE (6 s). Changes (dodbot.py.pre-stepaway):
- `flee` reads until a do_flee outcome line (FLEE_EXPECT).
- `step_away()`: after a flee the bot takes one exit that doesn't lead back to the fled room, then reads the scroll. If it's caught first (fighting, or "fighting YOU"/"lunges at you" on arrival), it reads no scroll, and the fight loop flees again (194k, not an average 486k).

**No scroll in combat; no resting in the Sands (12-11).** 20:37–22:37 lost ~520k net. skills.c do_recall: a scroll read while fighting fails half the time ("You failed! You lose 324350 exps", 5% of the level) and otherwise costs 10% ("You recall from combat! You lose 648700 exps"). A flee costs 194,610. Both happened today:
- 21:27: a yellow dragon arrived between the flee and the scroll.
- 22:29: the flee landed in the lamia's room. The prompt already showed a foe, and the bot read the scroll anyway, then fled twice more.

Changes (dodbot.py.pre-sandsrest):
- The instant scroll after a flee requires `not self.fighting`. When still fighting, the normal flee rules run again.
- In a first_areas area (the Sands), below 70% hp the bot reads the scroll home instead of resting, however near a "safe" room is. At 22:00 a troll broke its rest at 669, and the 7-step walk to another safe room at 500/804 (the shifting exits put it off course) met a troll: down to 90 hp.
- The "finish a foe that is nearly dead" exception needs 2.5 × the worst round and 25% hp in the Sands (1.5 × and 15% elsewhere).

The race at 21:27, a pursuer arriving after the flee, can't be seen in advance.

**At L47, recent earners stay prey despite a low rating (12-11).** L47 came at 19:28. After it the patrol found "nothing to hunt" (20:13), and only 2 fights paid (160k) in the next hour. The Sands trolls (L42, best kill 472k) were re-rated exp −3, str 3. That trips the "far below us, built up, unbeaten" rule, written for Dell's girl and Delryn. A troll is aggressive and always starts the fight, and wins are recorded only for fights the bot picks, so the trolls never had any. The rule now spares a kind that is an `earner()`: it paid 3k+ within EARNER_SPAN (24 h). At L47 kill_level puts the trolls at 46. (dodbot.py.pre-earnerprey) Also from this window: at 20:16 a yellow dragon breathed three times (~200 each) and the bot fled correctly at 286/851 (194,610 xp at L47). The scroll was read at once and no rooms were shut.

**The lamia is fled again at any hp; a scroll is always kept in hand (12-11).** The 90% experiment failed at 17:43. From 785/791 the lamia took the bot to 279 while it was itself only "bleeding freely" (about 5 wounds/injures a round at its best). Then the bot fled. No scroll was in hand: one sat in the bag because the hand-refill required `len(inv) < 5`, and the pack now holds 9 with 6 kinds carried. The lamia caught the bot twice more (229, then 157 hp): 3 flees, 559k. Changes:
- Config `flee_mobs_hp` is now 1.01, so the lamia is always fled at once (dodbot.py.pre-lamiafight's rule stays, set off).
- inventory() records the "(n/cap)" counts, and the scroll goes into hand whenever n < cap.
- The instant scroll after a flee does "get return bag" when none is in hand (dodbot.py.pre-handscroll).

**The lamia is fought from 90% hp (12-11).** After the Sands reopened at 14:57, 14:57–16:37 paid ~1.7M (7 Sands fights, 208k–468k each). The scroll for water that was 55 steps away worked at 15:53. At 16:18 the lamia met the bot at 785/785. It landed one 23-hp nick in three rounds while parrying and dodging, yet the flee_mobs rule fled twice (#6307, then #6306 after it followed): 372k lost. The flee_mobs rule now applies only when the fight starts below `flee_mobs_hp` (default 0.9) of max hp. From higher hp the lamia is fought under the normal flee rules, and a Sands flee reads the scroll at once, so the 05:04 chain can't happen again. Logged as "a flee_mob is on us … fighting it". (dodbot.py.pre-lamiafight)

**A flee costs 186k at L46, so the bot flees less readily; Sands flees shut no rooms (12-11).** "You flee head over heels from combat, losing 186330 experience": one flee costs about one Sands kill, or six tunnel fights. 12:37–14:37 had three flees (~560k), and tnl went from 2.96M back up to 3.13M:
- 13:24, #6450: a yellow dragon remembered the bot ("Alas, we meet again"). Its opening breath did 241 (and destroyed the eye of Corlithius). The "hp ≤ 2.5 × worst round" rule fled at 572/841. The dragon followed, and the bot then killed it from 572 down to 439.
- Sands rooms are rated 45, so every Sands flee counted as a "reflee" and shut 48–54 rooms to L50 (12:14, 13:24). That cut off the Sands both times.
- 14:04, #1073: a giant cave rat (L35, 2,000 hp, pays nothing at L46) joined a cave fisher fight. The bot fled at 324/841 (38%) although the rat's worst round was ~56. The rat followed and interrupted the scroll, so the bot fled a second time.

Changes (dodbot.py.pre-fleecost):
- When the foe's worst round is under a quarter of current hp, the flee floor is 30% instead of 40%.
- In first_areas, the bot flees at 2 × the worst round instead of 2.5 ×.
- No rooms are shut after a flee in first_areas, because their mobs roam.
- A flee in first_areas is always followed at once by a scroll of return.

Hook `unshut_6450.py` puts the 54 Sands rooms back to 45 at the next home restart.

**In the Sands, water and food trips more than 15 steps away use a scroll home (12-11).** At 12:14 the bot came out of a 186k fight at 436/841 and rested in a safe room. It woke up thirsty, with the nearest water 55 steps away across the Sands. At #6303 a yellow dragon (sandfire.are #6304: L46, aggressive) caught it at 393 hp. The flee cost 186,330 XP. It was the second flee in that room, so 48 rooms around the Sands entrance were shut to L50 and the Sands were cut off again. Changes:
- `roam_trip_home()`: in a first_areas area, if the water or food goal is more than 15 steps away (or has no known path), handle_thirst and handle_hunger read a scroll of return first. The Magical Room is one step from a fountain.
- The hook `unshut_6303.py` puts the 50 Sands rooms at danger 50 back to 45 (the guardian room #6363 is left alone). It runs at the next home restart.

**The tunnel corridor to the Sands is never quarantined (12-11).** The only way to the Sands is through the tunnels: #1002 … #1023, #1028, #1035, #1038, #1046 … #1099, then north to #6300, past the trapper's and the fisher's rooms. At 09:00 the bot left the Sands at 546/841, hungry with no food, for a healer 39 steps away. A giant cave rat ambushed it at junction #1046, and the flee shut 17 rooms to L47, which cut the Sands off for a level. 08:44–10:37 then earned ~93k in the tunnels and Arravale. Changes:
- Config `corridor_rooms`: these 31 rooms are skipped by quarantine_near. Rooms around them are still shut.
- In a first_areas area, a healer more than 15 steps off below 75% hp now means a scroll home instead of the walk. That also fixes food.
- Hook unshut_1046.py restores the 17 rooms from the 06:39 backup.

**The Sands push alignment toward good, so they wait for −350 (12-11).** fight.c align_compute moves the killer toward the victim: by 1/20 of the gap outside ±350, and by a quarter inside it. The Sands earners (yellow dragon, lamia, trolls, manscorpion) are all −1000. Their kills took Cartobot from −1000 to +508 in a few hours. The Half-Troll race trouble set in (mental state ~−100 by 08:01), and the hurt fights followed. Config `first_areas_max_align` (−350): above it the stay patrol skips the first_areas (the Sands) entirely, and the filler kills, Arravale's good townsfolk, bring it back down (from 0 a good kill is −125, then −187 …). Also from this window:
- **06:50:** at 332/795 (42%) the bot rested in a Sands room, was attacked at 168 and fled. In a first_areas area the "no haven" recite now fires below 60% (was 40%).
- **07:17:** the stone guardian (#6307: L48 sentinel, ~3,900 hp) disarmed it twice, 466 → 151. Its room #6363 is shut to 99 in config.
- **Fast recite:** the instant recite after a flee worked both times (06:50, 07:17).
- **Hook unshut_1211.py:** put 61 Sands rooms back to 45 (not #6324/6325/6363). It also restored the 18 tunnel rooms that the 08:21 cave fisher flee (fought in race trouble) had shut to L50.

**The lamia: flee at once, read the scroll first (12-11).** The first Sands stay (03:39–05:05) paid 1.32M in ~35 min, then 741k more. At 05:04 the lamia (sandfire.are #6310: L45, ~3,100 hp, aggressive, one spawn at #6407, roams) wore the bot from 455 to 284 hp while parrying and dodging nearly every blow. It hunted after each flee ("Alas, we meet again, Cartobot!"). The bot spent its first seconds after each flee on look, equipment, inventory and save, so the lamia caught it 5 more times: 6 flees in 22 s, 264 → 101 hp, about 1.1M XP, and 74 Sands rooms shut to L47/L50. Favor stayed loved. Changes:
- Config `flee_mobs` (["lamia"]): when one of them is fighting us (seen in the text), flee at once, like a guard joining. No rooms are shut for it, since it roams.
- After a flee from a flee_mob or guard, or any flee under 50% hp on the mainland, `recite` the scroll of return as the very first command.
- The 74 rooms went back to 45 (hook sands_unlamia.py), and the 3-flee rest was cleared after 1.5 h of it.
So a lamia meeting now costs one flee (~186k) and a scroll.

**Why the Sands stayed shut at L46, and first_areas (12-11).** Two things kept the bot out of the Sands after they "opened":
1. apply_avoid only ever raised a room's avoid_until (max with the old value). The rooms kept 46 from the old until 44, and passable() refuses avoid_until ≥ our level. The map had no path to the Sands at any level. Startup now recomputes avoid_until for every room inside a config or auto range, so lowering until_level works. A simulation showed only the 65 Sands rooms change (46 → 45).
2. The stay patrol visits areas by most recent pay. The tunnels' ~30k trapper kept them first, and the Sands, last paid on 12-07, were never reached. Their 12-07 pay (270–470k a fight) came entirely from aggressive trolls, lamia and the yellow dragon attacking the bot. So patrolling there is what pays, not choosing prey. Config `first_areas` (["Sands of Fire"]) now goes ahead of the paid list. The Sands rooms are reached through the tunnels (#1099 north → #6300, 24 steps from #1023).

The recheck rule also skips con 6 as "unrecognised", but con is exp + str, so 6 is also the top real rating (the dragons). This is left as it is: those mobs are too strong to pick as prey anyway.

**The Sands are re-rated first; a full disk is no longer a disconnect (12-11).** After the Sands opened (23:55), the bot sailed back to the tunnels. The trapper still pays ~30k a fight (mob levels are fuzzed ±1, plus damage XP), and the Sands mobs were still rated from L41 (dracolisk and brown dragon con 6), so nothing there counted as prey. recheck_areas now lists the Sands first, and the re-rating walk goes there before anywhere else. The 23:25 disk-full also dropped the link, even with the save() fix: the session-log write raised OSError, and step()'s handler treated any OSError as a connection error. The session-log write now skips on ENOSPC, and an ENOSPC in a step is logged and passed over.

**The tunnels pay nothing from L46, so the Sands open now (12-10).** fight.c xp_compute multiplies a mob's worth by URANGE(0, victim level − our level + 10, 13) / 10. A mob 10 or more levels below pays exactly 0, and one 3+ levels above pays 1.3×. In Orborlon the huge spider and trapper are L36 and the cave fisher L35, so all three earners went to 0 at L46 (the fisher already at L45). The bot marked them "no experience … not hunting it", and the 20:13 stay earned one 22k fight in 76 minutes. The Sands of Fire (L40–50: dracolisk L47, brown dragon L48, brass dragon L50, greater hatori L44, earth elemental L45 …) paid 270–470k a fight at L41–42. config until_level went 44 → 43, and the watcher hook open_sands.py lowers the 65 rooms' danger from 46 to 45 and clears the dry-stay rest. That opens them at L46. The 12-07 flees (6 in 2.3 h at L41–42) all came at ~30% hp, when an aggressive troll or lamia joined after a long fight. Now the bot has ~840 hp instead of 675. Rooms reopened within two levels are entered only at 90%+ hp, 3 flees end a stay, and favor_low stops it. Watch the flees.

**A full disk no longer drops the link (12-10).** Twice on 12-10 (17:55 and 20:06) other programs filled the disk for a moment. save() raised "No space left on device" out of the loop, and the bot logged out and back in about 10 seconds later. Link-dead in a fight overseas, it would take free hits. save() now logs "save skipped" and keeps playing. The old files stay whole (tmp + replace), and the next save tries again a minute later.

**The cave fisher's rooms reopened after a hurt-bot flee (12-10).** At 16:52 the cave fisher (#1074), already on the kill cap, paid 0. Then a giant cave rat (L35, not aggressive, ~2,050 hp) joined the fight at 391/777 hp. The bot fled at 311 (−178k XP; favor stayed loved). The flee quarantined #1067/1068/1073/1074/1077/1078 to L46, which shut the fisher and the patrol loop until L47, about 24 hours of tunnel pay. It was the first flee there since 12-07, and it came from two mobs at half hp, not from a mob beyond it. A watcher hook (reopen_1074.py) restores their old levels (42/42/0/0/42/0) at the next home restart. A second flee there quarantines them again as usual.

**The paladin school stays shut to L50 (12-10).** The paladin school (#30000–30079) would have reopened at L48. Its grayknights killed the bot at L9, L13, L21 and L29. scotia.are has two aggressive L45 grayknights (~2,100 and ~2,900 hp) and an aggressive minotaur (L35). A level adds only ~6 hp, so L48 isn't enough. It now reopens at L53.

**Cursed stones are skipped when making room (12-09).** At 15:43 the inventory was full at 10/10. The make-room pass always tried the pink stone and the pink-and-green stone first ("You can't let go of it": they are cursed). It never got to the spare lucky dice or the keys. So it could not buy food at Gwendasa's (#90827): "You can't carry that many items." It sat there hungry until the stay ran dry. Items that answer "can't let go" now go into state.json `nodrop`, and the pass skips them. stow() also bags a second scroll of return. "(Magical) a scroll of return" and "a scroll of return" are different names, and each had kept one out.

**The Jihad is the Garden's (12-09).** Before L45 I checked what reopens. The Fields of the Jihad (#5629–5660) and the knoll #5512, whose winds of change teleport into them, were held only by a danger-44 mark. That mark ends at L45; their config closures had run out at L34 and L40. They belong to garden.are (L80–100). The shade there is L93, ~28,000 hp, 8d6+102 and aggressive. Both ranges are now shut to 99. The tunnel shore and underground lake (#1087–1089), a dead end with no mobs where it drowned on 12-07, are shut to 99 too.

**Shorter rest after a dry stay (12-09).** The 21:42 stay earned nothing because the lightning closure had cut off the tunnels. It ended at 22:57 under "under 30000 xp earned in 75 min", which brings the 3-hour MAINLAND_REST. The bot then ground 0-XP home mobs until 00:37. From L40 home pays nothing and the tunnels refill in 10–15 minutes, so a dry ending now waits MAINLAND_DRY_REST (45 minutes). Dry endings are rare: none from 12-02 to 12-08.

**Lightning deaths blame nothing (12-08).** At 21:12 the bot died at #4604, in Shadow Wood, from 745/808 hp, walking out of the tunnels. Both lightning rolls hit on one echo. In update.c, "Lightning flashes in the sky." is both str1[0] and str1[1], so that echo rolls 1 in 70 twice, each for 80% of max hp. on_death shut 13 rooms around #4604 to L46. #4604/#4605 are the only way into the tunnels, so the next stay earned nothing for 90 minutes. on_death now skips the room quarantine, the mob blame and close_deadly_area when "flows through your body" came within 20 s. The 13 rooms and the area_deaths entry were undone while the bot was stopped at home. Lightning is rare: 2 echoes in 11 MB of session log.

**A sentinel's lair is shut alone (12-08).** At 19:23 the behir in #1041 breathed lightning twice ("_demolishes_") and took the bot from 771 to 382 hp, a flee. quarantine_near shut 6 rooms to L48, among them #1046, the only way from junction #1038 to the trapper and cave fisher. That cut them off for the third time that evening. The behir is a sentinel (act 99: sentinel and aggressive), so it never leaves #1041. lairs.json, made by make_lairs.py from ~/dod_src, lists the 651 rooms where an aggressive sentinel is reset. When the room it fled from is one of those, and its last-seen lines include the lair mob, quarantine_near now shuts only that room. The 5 extra rooms were set back while the bot was stopped at home. The pocket also left it hungry with no path to food from #1040 at 19:38, which cost a scroll.

**L44 reopenings (12-08).** L44 came at 16:39. The High Magus Tower's config closure (until 41, +2) ran out, and the bot went straight to checkpoint #18074. The sentinels disarmed and blinded it, 807 → 239 hp, a flee. That's their third mauling (L19, L29, L44), and the tower is an L24–36 area, so its range is now shut to 99. At 17:27 the four bowlers in dead-end #1043 (L38, ~1,650 hp each, never killed) took it from 728 to 303 hp. That flee also shut junction #1038, the only way to the trapper, cave fisher and behir. #1043 is shut to 99 in config, and #1038/#1045 were set back to 42 while the bot was stopped at home.

**"Fled again" means recently reopened (12-08).** From 14:37 to 16:28 on 12-08, nine paid fights earned 510k. That was half the previous window's rate, because only the huge spider (#1032) still paid. The trapper (#1066), cave fisher (#1074) and behir (#1041) had been unreachable since 22:29 on 12-07. That night, the hurt walk to a healer after a kill-cap ending fled an attacker in #1058 at L41. #1058 still carried a danger mark of 37 from the L25–30 cave-fisher flees. Any danger mark above 0 counted as "fled again", so 25 rooms were shut to L46. A flee now counts as "fled again" only when the room's old mark is within REFLEE_LEVELS (3) of our level. Otherwise it's a plain flee (level+1). The 25 rooms were set back to 42 while the bot was stopped at home. The stay-end scroll already stops that hurt walk.

**Guards (12-08).** L43 came at 03:11. Death 73 followed at 03:33. With the brave areas dry, the bot attacked a young boy in Arun (#21188), and a peace keeper walked in. The keeper has spec_guard (special.c): a guard joins any fight in its room against a fighter with alignment under 300, and ours is −1000. It disarmed the bot and cast dispel evil for 175–260 a cast. The bot fled at 201 hp, and the keeper followed and killed it. guards.json now holds the room lines of the 93 spec_guard mobs, taken from ~/dod_src. Names are also learned from "X screams 'PROTECT THE INNOCENT". fight() won't start a fight with a guard in the room. If a guard joins anyway, the bot flees at once and reads a scroll home.

**Standing in the haven is not "no haven" (12-08).** path_to returns [] when we're already in the room. rest() tested `not haven`, so at 02:16, hurt in the Dell healer room (#21052), it read a scroll home and ended a paying stay. It now tests `haven is None`. The hurt came from DoD's lightning strike (update.c): 80% of max hp, 1 in 70 per lightning echo, only when outside and awake. It's rare (one hit in the logs), so the bot doesn't handle it.

**Kill cap waits for pay to stop (12-08).** At 22:48 on 12-07 a ninth large spider ended a stay 2 minutes in, costing a fare, a scroll and 35 minutes. Meanwhile the other tunnel kinds paid 126k–145k a fight on the next stay. A capped_far ending now also needs 15 minutes without 30k pay (CAPPED_FAR_GAP).

**Scroll home when a stay ends (12-07, late).** Death 72 at 20:51 was the #1089 drowning once more: the bot was still on the old code, overseas. At 22:28 a kill-cap ending sent the bot walking 29 steps at 304/687 hp through the tunnels to a healer. The trapper ambushed it at #1058 and hunted it: two flees. When a stay ends on the mainland, the bot now reads a return scroll if it has 2 or more. The scroll costs 23 cp against a 50 cp fare, and it skips the walk.

**Buying the right item; no sleeping in water (12-07, evening).** The bot was buying the cure poison potions by one keyword, so it got Blackmoor's black poisoning powder instead, 10 times. It now buys with `buy 'potion cure poison'`, since SMAUG's buy needs every quoted word in the item's keywords. Extra food beyond 2 now goes in the bag, so the potions fit: 6 iron rations had been taking up 6 of 8 slots. Twice (18:42, 20:02), the tunnel patrol ended in #1089, An Underground Lake. The bot slept there waiting for respawns and sank, losing 206 hp in 8 s, then read a scroll home, which ended the stay. Before sleeping, it now walks out of lake/underwater rooms (WET_ROOM, or rooms marked `drowns`).

**Cure poison potions (12-07).** At 17:4x a huge spider in the Orborlon tunnels (#1032) poisoned the bot. DoD poison quarters hp regen, does 6 damage a tick and raises mental state. Asleep in a mainland healer room, the bot went from 288 to 260 hp in 10 minutes. It read a scroll home and spent another 35 minutes healing before it could sail again. The poison lasted about 40 minutes. The bot now keeps 2 potions of cure poison (WANTS; Blackmoor #17025, 16 cp) and withdraws from the bank to buy them. It quaffs one before resting, or wakes to quaff one when "You shiver and suffer" shows while it sleeps. The in-combat healing quaff skips them.

**Sands of Fire shut until L46 (12-07).** The area's mobs are L40–50 with 1,850–9,000 hp. Its desert trolls (L42, ~2,400 hp) and lamia (L45) are aggressive, and they attacked whenever the bot was hurt. A won troll fight paid 270k–470k, but there were six flees from 13:19 to 15:36, and favor dropped to honored twice. avoid_ranges now has 6300–6499 until_level 44 (+2 margin). The Orborlon tunnels stay open.

**Blown off course on the way to rest (12-07).** The Sands of Fire wind moves you to a random room. At 14:19 it dropped the bot in #6389 on its way to a safe room. The bot slept beside a desert troll and had to flee (148k xp). rest() now re-paths to the haven, up to 3 times, before lying down. The same window, the Orborlon tunnels and the Sands of Fire paid 45k–472k per fight, and tnl fell from 3.25M to about 1.1M.

**Fisherman is not food (11-27).** `floor_food()` matched `FOOD_ITEM` anywhere in a line, so
  "A fisherman is here trying his luck." (#21004) was floor food, and the hungry bot walked
  back to him every 15 s ("get fish": "I see no fish here."). It now uses `FLOOR_FOOD`, the
  same words bounded (`\bfish\b`, plurals allowed), which also drops beggar (egg), troll
  (roll), appears (pear) and piece (pie).
  **Eating blind in the dark (11-18, `dodbot.py.pre-blindeat`).** Below the drop the
  lantern burned out. In the dark only magical items are listed, in the inventory and the
  bag. So `handle_hunger` found no food, and the bot read a 23 cp scroll out for "no food
  or water known" (21:10 and 22:00), eating a pear and a berry right after. Now, when the
  inventory hides items or the light slot is empty, `eat_blind()` tries `eat <food>` for
  common food keywords, then `get <food> bag` and eat, before giving up.
- Shop `list` output is parsed in DoD's form (`31 A healing potion .... [8 cp 3 sp]`:
  level, item, price in coins) and loosely in the old form (`[Lv Price] Item`, a bare
  price is copper, coin amounts like `2 gp` also work). Until 2026-11-05 only the old
  form was understood, so no shop was ever recorded and the scrolls of return sold at
  #21162 were never bought; `list_tried` was cleared then so every shop gets listed again. Each new shop's raw `list` is logged as `SHOP #vnum`,
  so check that line if purchases look wrong.

## Flood guard

`Conn.send` slows to one command per 5 s once the same command has been sent 10
times running (the MUD answers floods with "PUT A LID ON IT"), and logs a warning.
