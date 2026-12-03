export type ResourceType = 'm' | 'bp' | 'psi';

export interface ParsedVitals {
  format: 'default_normal' | 'default_combat' | 'bot_standard' | 'bot_combat';
  inCombat: boolean;
  hpCur: number;
  hpMax: number;
  resourceType?: ResourceType;
  resourceCur?: number;
  resourceMax?: number;
  manaCur?: number;
  manaMax?: number;
  bpCur?: number;
  bpMax?: number;
  mvCur: number;
  mvMax?: number;
  roomVnum?: number;
  xpCur?: number;
  xpNeeded?: number;
  alignment?: number;
  timeOfDay?: string;
  opponentCondition?: string;
}

export interface HlistTopic {
  minLevel: number;
  primaryKeyword: string;
  aliases: string[];
  keywordsRaw: string;
}

export interface SlistSkill {
  className: string;
  type: 'Spell' | 'Skill' | 'Weapon' | 'Tongue';
  level: number;
  name: string;
  adeptPct: number;
}

export interface ParsedEventRecord {
  lineNumber: number;
  kind: string;
  plain: string;
  rawAnsi: string;
  summary: string;
}

export interface StreamParseResult {
  latestVitals: ParsedVitals | null;
  events: ParsedEventRecord[];
  hlistTopics: HlistTopic[];
  slistSkills: SlistSkill[];
  unknownLines: Array<{ lineNumber: number; rawAnsi: string; plain: string; contextMode: string }>;
}

const ANSI_REGEX = /\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07/g;
const NORMAL_PROMPT_RE = /^\[(\d+)\/(\d+)hp (\d+)\/(\d+)(m|bp|psi) (\d+)\/(\d+)mv Room: <#(\d+)> \] >\s*$/;
const COMBAT_PROMPT_RE = /^<(\d+)\/(\d+)hp (\d+)\/(\d+)(m|bp|psi) (\d+)mv (\d+)\/(\d+) (-?\d+) >\[([^\]]+)\]\s*$/;
const BOT_PROMPT_RE = /^\[BOT\|(\d+)\/(\d+)hp (\d+)\/(\d+)m (\d+)\/(\d+)bp (\d+)\/(\d+)mv (-?\d+) (\d+)\/(\d+) ([^\s]+) Room:<#(\d+)>\] >\s*$/;
const BOT_FPROMPT_RE = /^<BOTF\|(\d+)\/(\d+)hp (\d+)\/(\d+)m (\d+)\/(\d+)bp (\d+)\/(\d+)mv (-?\d+) (\d+)\/(\d+) ([^\s]+) Room:<#(\d+)> Opp:(.*)>\s*$/;

const HLIST_HEADER_RE = /^Help Topics in level range (\d+) to (\d+):$/;
const HLIST_ENTRY_RE = /^\s*(\d+)\s+(.+)$/;
const KEYWORD_TOKEN_RE = /'([^']+)'|(\S+)/g;
const SLIST_ENTRY_RE = /(Spell|Skill|Weapon|Tongue)\s+(\d+):\s+(.+?)\s*\((\d+)%\)/g;

const MOB_DEAD_RE = /^(.+?) is DEAD!!$/;
const XP_RE = /^You receive (\d+) experience points\.$/;
const CORPSE_LOOT_RE = /^You get (\d+) ([a-zA-Z ]+?) from the corpse of (.+?)\.$/;
const CORPSE_HOLDS_RE = /^the corpse of (.+?) holds:\s*(.+)\.$/;
const AVOIDANCE_RE = /^You (dodge|parry) (.+?)'s attack\.$/;
const CONDITION_RE = /^(.+?) (is slightly scratched|has some cuts|is DYING)\.$/;
const MOB_FLOAT_ARRIVAL_RE = /^(.+?) floats (up|down|in from the (?:north|south|east|west|northeast|northwest|southeast|southwest|up|down))\.$/;
const OUTGOING_SMITE_RE = /^Your (.+?) (\*{2,4}\s+[A-Z]+\s+\*{2,4}) (.+?)[!.]?$/;
const OUTGOING_HIT_RE = /^Your (.+?) ([A-Za-z]+) (.+?)[!.]?$/;
const INCOMING_HIT_RE = /^(.+?)'s (.+?) ([a-zA-Z]+) you[.!]$/;

export function stripAnsi(input: string): string {
  return input.replace(ANSI_REGEX, '').replace(/\r/g, '');
}

export function extractKeywords(keywordStr: string): string[] {
  const tokens: string[] = [];
  KEYWORD_TOKEN_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = KEYWORD_TOKEN_RE.exec(keywordStr)) !== null) {
    tokens.push(match[1] !== undefined ? match[1] : match[2]);
  }
  return tokens;
}

export function parseMudStream(rawText: string, slistClass = 'Mage'): StreamParseResult {
  const rawLines = rawText.split('\n');
  let latestVitals: ParsedVitals | null = null;
  const events: ParsedEventRecord[] = [];
  const hlistTopics: HlistTopic[] = [];
  const slistSkills: SlistSkill[] = [];
  const unknownLines: StreamParseResult['unknownLines'] = [];

  let mode: 'normal' | 'hlist' | 'slist' = 'normal';
  let pendingHlist: { lineNumber: number; minLevel: number; parts: string[]; rawAnsi: string } | null = null;
  let slistBuffer = '';

  const flushHlist = () => {
    if (!pendingHlist) return;
    const kwRaw = pendingHlist.parts.join(' ').trim();
    const tokens = extractKeywords(kwRaw);
    if (tokens.length > 0) {
      const topic: HlistTopic = {
        minLevel: pendingHlist.minLevel,
        primaryKeyword: tokens[0],
        aliases: tokens,
        keywordsRaw: kwRaw,
      };
      hlistTopics.push(topic);
      events.push({
        lineNumber: pendingHlist.lineNumber,
        kind: 'hlist_entry',
        plain: kwRaw,
        rawAnsi: pendingHlist.rawAnsi,
        summary: `Lvl ${topic.minLevel} -> ${topic.primaryKeyword} (${topic.aliases.length} keywords)`,
      });
    }
    pendingHlist = null;
  };

  const drainSlist = (lineNumber: number, force: boolean) => {
    SLIST_ENTRY_RE.lastIndex = 0;
    const matches: Array<{ start: number; end: number; match: RegExpExecArray }> = [];
    let m: RegExpExecArray | null;
    while ((m = SLIST_ENTRY_RE.exec(slistBuffer)) !== null) {
      matches.push({ start: m.index, end: m.index + m[0].length, match: m });
    }
    if (matches.length === 0) {
      if (force && slistBuffer.trim()) {
        unknownLines.push({
          lineNumber,
          rawAnsi: slistBuffer.trim(),
          plain: slistBuffer.trim(),
          contextMode: 'slist',
        });
        slistBuffer = '';
      }
      return;
    }

    let consumedEnd = 0;
    for (let i = 0; i < matches.length; i++) {
      const isLast = i === matches.length - 1;
      if (isLast && !force && !slistBuffer.trimEnd().endsWith(')')) {
        break;
      }
      const gm = matches[i].match;
      const skill: SlistSkill = {
        className: slistClass,
        type: gm[1] as SlistSkill['type'],
        level: Number(gm[2]),
        name: gm[3].trim(),
        adeptPct: Number(gm[4]),
      };
      slistSkills.push(skill);
      events.push({
        lineNumber,
        kind: 'slist_entry',
        plain: gm[0],
        rawAnsi: gm[0],
        summary: `${skill.type} Lvl ${skill.level}: ${skill.name} (${skill.adeptPct}%)`,
      });
      consumedEnd = matches[i].end;
    }
    slistBuffer = slistBuffer.slice(consumedEnd).trimStart();
  };

  for (let idx = 0; idx < rawLines.length; idx++) {
    const lineNumber = idx + 1;
    const rawAnsi = rawLines[idx];
    const plain = stripAnsi(rawAnsi);
    const trimmed = plain.trim();

    const vitals = tryParsePrompt(plain);
    if (vitals) {
      flushHlist();
      if (slistBuffer.trim()) drainSlist(lineNumber, true);
      mode = 'normal';
      latestVitals = vitals;
      events.push({
        lineNumber,
        kind: vitals.inCombat ? 'prompt_combat' : 'prompt_standard',
        plain: trimmed,
        rawAnsi,
        summary: vitals.inCombat
          ? `Combat HP ${vitals.hpCur}/${vitals.hpMax} · Align ${vitals.alignment ?? '?'} · ${vitals.timeOfDay ?? ''}`
          : `HP ${vitals.hpCur}/${vitals.hpMax} · ${vitals.resourceCur ?? vitals.manaCur}/${vitals.resourceMax ?? vitals.manaMax}${vitals.resourceType ?? 'm'} · Room #${vitals.roomVnum}`,
      });
      continue;
    }

    if (!trimmed) continue;

    const hHdr = HLIST_HEADER_RE.exec(trimmed);
    if (hHdr) {
      flushHlist();
      if (slistBuffer.trim()) drainSlist(lineNumber, true);
      mode = 'hlist';
      events.push({
        lineNumber,
        kind: 'hlist_header',
        plain: trimmed,
        rawAnsi,
        summary: `hlist range ${hHdr[1]} to ${hHdr[2]}`,
      });
      continue;
    }

    if (mode === 'hlist') {
      SLIST_ENTRY_RE.lastIndex = 0;
      if (SLIST_ENTRY_RE.test(trimmed)) {
        flushHlist();
        mode = 'slist';
        slistBuffer = `${slistBuffer} ${trimmed}`.trim();
        drainSlist(lineNumber, false);
        continue;
      }
      const hEntry = HLIST_ENTRY_RE.exec(plain);
      if (hEntry) {
        flushHlist();
        pendingHlist = {
          lineNumber,
          minLevel: Number(hEntry[1]),
          parts: [hEntry[2].trim()],
          rawAnsi,
        };
        continue;
      } else if (pendingHlist) {
        pendingHlist.parts.push(trimmed);
        pendingHlist.rawAnsi += '\n' + rawAnsi;
        continue;
      }
    }

    SLIST_ENTRY_RE.lastIndex = 0;
    const looksLikeSlist = SLIST_ENTRY_RE.test(trimmed);
    if (mode === 'slist') {
      if (slistBuffer || looksLikeSlist) {
        slistBuffer = `${slistBuffer} ${trimmed}`.trim();
        drainSlist(lineNumber, false);
        if (!slistBuffer) mode = 'normal';
        continue;
      }
      mode = 'normal';
    }

    if (looksLikeSlist) {
      mode = 'slist';
      slistBuffer = trimmed;
      drainSlist(lineNumber, false);
      if (!slistBuffer) mode = 'normal';
      continue;
    }

    if (trimmed === 'You are a mite peckish.' || trimmed === 'You are really hungry.') {
      events.push({
        lineNumber,
        kind: 'hunger',
        plain: trimmed,
        rawAnsi,
        summary: trimmed === 'You are really hungry.' ? 'Hunger severity 2 (urgent)' : 'Hunger severity 1',
      });
      continue;
    }

    const combat = tryParseCombat(trimmed);
    if (combat) {
      events.push({
        lineNumber,
        kind: combat.kind,
        plain: trimmed,
        rawAnsi,
        summary: combat.summary,
      });
      continue;
    }

    unknownLines.push({ lineNumber, rawAnsi, plain: trimmed, contextMode: mode });
    events.push({
      lineNumber,
      kind: 'unknown',
      plain: trimmed,
      rawAnsi,
      summary: 'Logged to unknown_lines (unverified format)',
    });
  }

  flushHlist();
  if (slistBuffer.trim()) drainSlist(rawLines.length, true);

  return { latestVitals, events, hlistTopics, slistSkills, unknownLines };
}

function tryParsePrompt(plain: string): ParsedVitals | null {
  const s = plain.trim();
  let m = BOT_PROMPT_RE.exec(s);
  if (m) {
    return {
      format: 'bot_standard',
      inCombat: false,
      hpCur: Number(m[1]),
      hpMax: Number(m[2]),
      manaCur: Number(m[3]),
      manaMax: Number(m[4]),
      bpCur: Number(m[5]),
      bpMax: Number(m[6]),
      mvCur: Number(m[7]),
      mvMax: Number(m[8]),
      alignment: Number(m[9]),
      xpCur: Number(m[10]),
      xpNeeded: Number(m[11]),
      timeOfDay: m[12],
      roomVnum: Number(m[13]),
    };
  }
  m = BOT_FPROMPT_RE.exec(s);
  if (m) {
    return {
      format: 'bot_combat',
      inCombat: true,
      hpCur: Number(m[1]),
      hpMax: Number(m[2]),
      manaCur: Number(m[3]),
      manaMax: Number(m[4]),
      bpCur: Number(m[5]),
      bpMax: Number(m[6]),
      mvCur: Number(m[7]),
      mvMax: Number(m[8]),
      alignment: Number(m[9]),
      xpCur: Number(m[10]),
      xpNeeded: Number(m[11]),
      timeOfDay: m[12],
      roomVnum: Number(m[13]),
      opponentCondition: m[14].trim(),
    };
  }
  m = NORMAL_PROMPT_RE.exec(s);
  if (m) {
    return {
      format: 'default_normal',
      inCombat: false,
      hpCur: Number(m[1]),
      hpMax: Number(m[2]),
      resourceCur: Number(m[3]),
      resourceMax: Number(m[4]),
      resourceType: m[5] as ResourceType,
      mvCur: Number(m[6]),
      mvMax: Number(m[7]),
      roomVnum: Number(m[8]),
    };
  }
  m = COMBAT_PROMPT_RE.exec(s);
  if (m) {
    return {
      format: 'default_combat',
      inCombat: true,
      hpCur: Number(m[1]),
      hpMax: Number(m[2]),
      resourceCur: Number(m[3]),
      resourceMax: Number(m[4]),
      resourceType: m[5] as ResourceType,
      mvCur: Number(m[6]),
      xpCur: Number(m[7]),
      xpNeeded: Number(m[8]),
      alignment: Number(m[9]),
      timeOfDay: m[10],
    };
  }
  return null;
}

function tryParseCombat(s: string): { kind: string; summary: string } | null {
  let m = MOB_DEAD_RE.exec(s);
  if (m) return { kind: 'combat_kill', summary: `Kill confirmed: ${m[1]}` };
  m = XP_RE.exec(s);
  if (m) return { kind: 'combat_xp', summary: `XP gained: +${Number(m[1]).toLocaleString()}` };
  m = CORPSE_LOOT_RE.exec(s);
  if (m) return { kind: 'combat_loot', summary: `Looted ${m[1]} ${m[2].trim()} from ${m[3].trim()}` };
  m = CORPSE_HOLDS_RE.exec(s);
  if (m) return { kind: 'combat_corpse_contents', summary: `Corpse of ${m[1].trim()}: ${m[2].trim()}` };
  m = AVOIDANCE_RE.exec(s);
  if (m) return { kind: 'combat_avoidance', summary: `Avoided (${m[1]}) vs ${m[2]}` };
  m = CONDITION_RE.exec(s);
  if (m) return { kind: 'combat_condition', summary: `Condition: ${m[1]} -> ${m[2]}` };
  m = MOB_FLOAT_ARRIVAL_RE.exec(s);
  if (m) return { kind: 'combat_arrival', summary: `Arrival: ${m[1]} (${m[2]})` };
  m = OUTGOING_SMITE_RE.exec(s);
  if (m) return { kind: 'combat_outgoing', summary: `Outgoing ${m[1]} [${m[2]}] -> ${m[3]}` };
  m = OUTGOING_HIT_RE.exec(s);
  if (m) return { kind: 'combat_outgoing', summary: `Outgoing ${m[1]} (${m[2]}) -> ${m[3]}` };
  m = INCOMING_HIT_RE.exec(s);
  if (m) return { kind: 'combat_incoming', summary: `Incoming ${m[2]} (${m[3]}) from ${m[1]}` };
  return null;
}

export function evaluateBpSafety(
  className: string,
  resourceType: ResourceType,
  cur: number,
  max: number
): { status: 'ok' | 'refill_needed' | 'critical_flee'; pct: number; message: string } {
  const usesBp = resourceType === 'bp' || className === 'Vampire' || className === 'Demon';
  const pct = max > 0 ? Math.round((cur / max) * 100) : 0;
  if (!usesBp) {
    return {
      status: 'ok',
      pct,
      message: `${className} uses ${resourceType} (non-fatal if depleted).`,
    };
  }
  if (cur <= 15 || (max > 0 && cur / max <= 0.2)) {
    return {
      status: 'critical_flee',
      pct,
      message: `CRITICAL (${cur}/${max} bp): bp reaching 0 is FATAL. Trigger recall/flee immediately.`,
    };
  }
  if (max > 0 && cur / max <= 0.35) {
    return {
      status: 'refill_needed',
      pct,
      message: `BUFFER LOW (${cur}/${max} bp): refill bp before starting the next fight.`,
    };
  }
  return {
    status: 'ok',
    pct,
    message: `Nominal bp reserve (${cur}/${max} bp).`,
  };
}

export function evaluateAlignmentSafety(
  alignment: number,
  minAlign: number,
  maxAlign: number
): { status: 'ok' | 'drifting' | 'out_of_range'; message: string } {
  if (alignment < minAlign || alignment > maxAlign) {
    return {
      status: 'out_of_range',
      message: `Alignment ${alignment} outside [${minAlign}, ${maxAlign}] — halt opposite-align kills/actions.`,
    };
  }
  const margin = Math.min(alignment - minAlign, maxAlign - alignment);
  if (margin <= 75) {
    return {
      status: 'drifting',
      message: `Alignment ${alignment} within ${margin} pts of boundary [${minAlign}, ${maxAlign}].`,
    };
  }
  return {
    status: 'ok',
    message: `Alignment ${alignment} safely inside [${minAlign}, ${maxAlign}].`,
  };
}

export function checkVnumCollision(
  vnum: number,
  title: string,
  area: string,
  knownRooms: Array<{ roomKey: string; vnum: number; title: string; area: string }>
): { roomKey: string; collisionWith: string | null } {
  const roomKey = `${vnum}::${title}::${area}`;
  const conflict = knownRooms.find((r) => r.vnum === vnum && r.roomKey !== roomKey);
  return { roomKey, collisionWith: conflict ? conflict.roomKey : null };
}
