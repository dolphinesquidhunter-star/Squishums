import mudletLua from '../../mudlet/dod_bot_bridge.lua?raw';
import configPy from '../../dod_bot_pkg/config.py?raw';
import dbPy from '../../dod_bot_pkg/db.py?raw';
import parserPy from '../../dod_bot_pkg/parser.py?raw';
import crawlerPy from '../../dod_bot_pkg/crawler.py?raw';
import mapperPy from '../../dod_bot_pkg/mapper.py?raw';
import brainPy from '../../dod_bot_pkg/brain.py?raw';
import testParserPy from '../../tests/test_parser.py?raw';
import testCrawlerPy from '../../tests/test_crawler.py?raw';
import testMapperPy from '../../tests/test_mapper.py?raw';
import windowsInstallMd from '../../docs/WINDOWS_INSTALL.md?raw';
import testChecklistMd from '../../docs/TEST_CHECKLIST.md?raw';

export interface DeliverableFile {
  id: string;
  path: string;
  name: string;
  category: 'Mudlet Lua' | 'Python Brain' | 'Tests' | 'Documentation';
  language: 'lua' | 'python' | 'markdown';
  summary: string;
  content: string;
}

export const DELIVERABLE_FILES: DeliverableFile[] = [
  {
    id: 'lua-bridge',
    path: 'mudlet/dod_bot_bridge.lua',
    name: 'dod_bot_bridge.lua',
    category: 'Mudlet Lua',
    language: 'lua',
    summary: 'Mudlet 5.0.2 TCP JSON-lines & HTTP fallback client, ANSI/decho capture, Mudlet mapper mirror, #botcheck/#botdiag diagnostics, and instant #botstop kill switch.',
    content: mudletLua,
  },
  {
    id: 'py-mapper',
    path: 'dod_bot_pkg/mapper.py',
    name: 'mapper.py',
    category: 'Python Brain',
    language: 'python',
    summary: 'Vnum-based DFS + flood-fill world mapper, Dijkstra pathfinder over verified room_exits, door/key handling, hidden keyword/skill scan, desync recovery, and danger flags.',
    content: mapperPy,
  },
  {
    id: 'py-crawler',
    path: 'dod_bot_pkg/crawler.py',
    name: 'crawler.py',
    category: 'Python Brain',
    language: 'python',
    summary: 'Autonomous resumable crawlers for hlist, help entries, 13-class slist, areas, deities, quests, clans, and socials headers.',
    content: crawlerPy,
  },
  {
    id: 'py-brain',
    path: 'dod_bot_pkg/brain.py',
    name: 'brain.py',
    category: 'Python Brain',
    language: 'python',
    summary: 'Asyncio TCP/HTTP bridge server, #botstop queue drain, 0.8-2.5s jitter / 0s combat dispatch, bp survival guard, and startup crawl + autonomous loop.',
    content: brainPy,
  },
  {
    id: 'py-parser',
    path: 'dod_bot_pkg/parser.py',
    name: 'parser.py',
    category: 'Python Brain',
    language: 'python',
    summary: 'Strict parser for normal/combat prompts, wrapped hlist & slist blocks, hunger warnings, combat lines, and unknown_lines.',
    content: parserPy,
  },
  {
    id: 'py-db',
    path: 'dod_bot_pkg/db.py',
    name: 'db.py',
    category: 'Python Brain',
    language: 'python',
    summary: 'Resumable SQLite schema for dod_master.db including help_topics, skills, rooms(vnum+title+area), room_exits, secret_discoveries, knowledge_claims, and unknown_lines.',
    content: dbPy,
  },
  {
    id: 'py-config',
    path: 'dod_bot_pkg/config.py',
    name: 'config.py',
    category: 'Python Brain',
    language: 'python',
    summary: 'Pacing jitter constants, bp thresholds, standardized prompt templates, and 13 class / 18 race lists.',
    content: configPy,
  },
  {
    id: 'test-mapper',
    path: 'tests/test_mapper.py',
    name: 'test_mapper.py',
    category: 'Tests',
    language: 'python',
    summary: 'Async tests for 105-room walk, reused vnum isolation, Dijkstra pathfinding, locked doors, secret exit discovery, danger avoidance, and desync recovery.',
    content: testMapperPy,
  },
  {
    id: 'test-parser',
    path: 'tests/test_parser.py',
    name: 'test_parser.py',
    category: 'Tests',
    language: 'python',
    summary: 'Unit tests for ANSI stripping, prompts, wrapped hlist/slist, combat lines, vnum collision, and bp thresholds.',
    content: testParserPy,
  },
  {
    id: 'test-crawler',
    path: 'tests/test_crawler.py',
    name: 'test_crawler.py',
    category: 'Tests',
    language: 'python',
    summary: 'Async integration tests for mid-crawl #botstop resume, idempotent re-runs, and refused slist class retries.',
    content: testCrawlerPy,
  },
  {
    id: 'doc-install',
    path: 'docs/WINDOWS_INSTALL.md',
    name: 'WINDOWS_INSTALL.md',
    category: 'Documentation',
    language: 'markdown',
    summary: 'Step-by-step Windows setup for Python 3.10+ and Mudlet 5.0.2 LuaSocket / HTTP bridge.',
    content: windowsInstallMd,
  },
  {
    id: 'doc-checklist',
    path: 'docs/TEST_CHECKLIST.md',
    name: 'TEST_CHECKLIST.md',
    category: 'Documentation',
    language: 'markdown',
    summary: 'Pre-flight #botstop verification, crawler, and 100-room mapper acceptance test checklist.',
    content: testChecklistMd,
  },
];

export interface SampleRequestItem {
  id: string;
  command: string;
  moduleBlocked: string;
  whyNeeded: string;
  status: 'needed' | 'auto_crawled_on_connect';
}

export const SAMPLE_OUTPUT_REQUESTS: SampleRequestItem[] = [
  {
    id: 'req-score',
    command: 'score',
    moduleBlocked: 'Prompt Token Verification & Stat Parser',
    whyNeeded: 'Ground Rule 10 requires verifying %r, %b/%B (blood/bp), %a, and class/level/race against live score output before trusting prompt tokens.',
    status: 'needed',
  },
  {
    id: 'req-help-prompt',
    command: 'help prompt',
    moduleBlocked: 'Standardized Prompt & Fprompt Setup',
    whyNeeded: 'Confirm exact tokens for psionicist psi vs mana, blood points (%b/%B), opponent condition (%c), and whether %r is supported in fprompt.',
    status: 'needed',
  },
  {
    id: 'req-help-align',
    command: 'help alignment && help align zapping',
    moduleBlocked: 'Alignment Guardrails & Target Filtering',
    whyNeeded: 'Exact numeric alignment bands per race/class (especially Demon, Vampire, Paladin, Angel) and zap thresholds must come directly from help files.',
    status: 'needed',
  },
  {
    id: 'req-look',
    command: 'look',
    moduleBlocked: 'Autonomous Room Mapper & Graph Router',
    whyNeeded: 'Room title, area indicator (if shown), exits line format, closed door markers, and mob/object line prefixes vary across SMAUG derivatives.',
    status: 'needed',
  },
  {
    id: 'req-bp-refill',
    command: 'help blood && help feed && help bite',
    moduleBlocked: 'Vampire & Demon Survival Refill Loop',
    whyNeeded: 'bp reaching 0 is fatal. Need verified commands and cooldowns/conditions for refilling bp before and during combat, plus recall/flee syntax.',
    status: 'needed',
  },
  {
    id: 'req-combat-meta',
    command: 'consider <mob> && eq && inventory && practice && train',
    moduleBlocked: 'Auto-Leveling, Gear Scoring & Skill Maxing',
    whyNeeded: 'Need exact output formatting for target difficulty (consider), wear slots & item stats (eq/identify), and trainer/practice messages.',
    status: 'needed',
  },
];

export const PRESET_LOGS: Array<{ id: string; label: string; slistClass: string; text: string }> = [
  {
    id: 'mixed-session',
    label: 'Prompt + Combat + Wrapped hlist/slist',
    slistClass: 'Mage',
    text: `\x1b[32m[41/41hp 58/129m 220/220mv Room: <#1716> ] >\x1b[0m
Help Topics in level range 0 to 50:
  0 'CREATE WATER' WATER
  1 BACKSTAB BS KICK
    KILL MURDER
Spell 1: armor (95%)    Spell 1: magic
missile (88%)
You are a mite peckish.
Your slash hits a big eel!
Your Apocalypse MUTILATES a big eel!
Your absorb **** SMITES **** a big eel
a big eel's tendril of lightning brushes you.
You dodge a big eel's attack.
a big eel is slightly scratched.
a big eel is DYING.
a white shark floats up.
a big eel is DEAD!!
You receive 143653 experience points.
You get 70 copper pieces from the corpse of a big eel.
the corpse of a big eel holds: Nothing.
The reef shimmers with an unfamiliar aura.
<4209/4209hp 110/110bp 1218mv 1470457881/29542119 -861 >[dusk]`,
  },
  {
    id: 'psionicist-hunger',
    label: 'Psionicist Prompt + Urgent Hunger',
    slistClass: 'Psionicist',
    text: `[180/210hp 340/400psi 195/220mv Room: <#4102> ] >
You are a mite peckish.
You are really hungry.
Skill 12: mind blast (75%)`,
  },
];

export interface SqliteTableDoc {
  name: string;
  purpose: string;
  keyColumns: string;
}

export const SQLITE_TABLES: SqliteTableDoc[] = [
  { name: 'help_topics', purpose: 'Full raw ANSI + plain help text keyed by first keyword with aliases JSON and min_level.', keyColumns: 'primary_keyword (PK), min_level, aliases_json, body_plain' },
  { name: 'skills', purpose: 'Class skill/spell/weapon/tongue proficiency table from slist <class>.', keyColumns: '(class, type, name) PK, level, adept_pct' },
  { name: 'class_crawl_status', purpose: 'Tracks 0-12 classes: done vs refused_wrong_class for auto-retry on class login.', keyColumns: 'class_name (PK), class_index, status' },
  { name: 'crawl_coverage', purpose: 'Records max character level covered by hlist so higher-level logins expand coverage.', keyColumns: 'crawl_name (PK), max_level_covered, status' },
  { name: 'rooms', purpose: 'World graph keyed by vnum + title + area with dangerous flags, sector, items/mobs seen.', keyColumns: 'room_key (PK), vnum, title, area, dangerous' },
  { name: 'room_exits', purpose: 'Directed room edges for verified-only Dijkstra pathfinding, door/key state, and secret flags.', keyColumns: '(from_room_key, direction) UNIQUE, to_room_key, verified' },
  { name: 'secret_discoveries', purpose: 'Hidden keyword/skill discoveries and commands that revealed secret exits.', keyColumns: '(room_key, keyword_matched, command_used) UNIQUE' },
  { name: 'areas / deities / quests / clans / socials_headers', purpose: 'World index tables including area avg mob level & recommended level ranges.', keyColumns: 'name / social_name (PK), level_range, rec_min_level' },
  { name: 'character_state', purpose: 'Singleton resumable vitals, resource_type (m/bp/psi), alignment, prompt verification flag.', keyColumns: 'id=1, hp_cur, resource_type, alignment, room_vnum' },
  { name: 'unknown_lines', purpose: 'Every unrecognized line with raw ANSI, stripped text, mode, room_vnum, and combat flag.', keyColumns: 'id, ts, raw_ansi, plain_text, context_mode, resolved' },
  { name: 'raw_logs', purpose: 'Complete chronological raw ANSI + stripped text audit log of every MUD line.', keyColumns: 'id, ts, raw_ansi, plain_text, is_prompt, parsed_kind' },
];

export const PREFLIGHT_CHECKLIST: Array<{ id: string; phase: string; label: string }> = [
  { id: 'chk-1', phase: 'Offline', label: 'Run python -m unittest discover -s tests -v (all 10 tests pass)' },
  { id: 'chk-2', phase: 'Mudlet', label: 'Load dod_bot_bridge.lua in Mudlet 5.0.2 and verify require("socket") returns true' },
  { id: 'chk-3', phase: 'Socket', label: 'Start brain.py, run #botconnect in Mudlet, confirm bot starts disabled' },
  { id: 'chk-4', phase: 'Kill Switch', label: 'Run #botstart then #botstop; confirm queues drain instantly and 0 commands fire afterward' },
  { id: 'chk-5', phase: 'Crawler', label: 'Interrupt mid-crawl with #botstop, run #botstart again, verify resume with 0 duplicates' },
  { id: 'chk-6', phase: 'Mapper', label: 'Walk 100 rooms with zero desync, verify Dijkstra shortest paths and secret exit discovery' },
  { id: 'chk-7', phase: 'Acceptance', label: 'Spot-check 10 random help_topics rows against live help <keyword> output' },
  { id: 'chk-8', phase: 'Sample Gate', label: 'Paste score, help prompt, help alignment, and look output before enabling combat/navigation' },
];
