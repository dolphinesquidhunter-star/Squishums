import test from 'node:test';
import assert from 'node:assert/strict';
import {
  stripAnsi,
  parseMudStream,
  evaluateBpSafety,
  evaluateAlignmentSafety,
  checkVnumCollision,
} from './dodParser';

test('stripAnsi removes SGR color codes cleanly', () => {
  const raw = '\x1b[1;31m[41/41hp 58/129m 220/220mv Room: <#1716> ] >\x1b[0m';
  assert.equal(stripAnsi(raw), '[41/41hp 58/129m 220/220mv Room: <#1716> ] >');
});

test('parseMudStream handles combat prompt, wrapped hlist, wrapped slist, combat lines, and unknown lines', () => {
  const sample = [
    '\x1b[32m[41/41hp 58/129psi 220/220mv Room: <#1716> ] >\x1b[0m',
    'Help Topics in level range 0 to 50:',
    "  0 'CREATE WATER' WATER",
    '  1 BACKSTAB BS KICK',
    '    KILL MURDER',
    'Spell 1: armor (95%)    Spell 1: magic',
    'missile (88%)',
    'Your Apocalypse MUTILATES a big eel!',
    'a big eel is DEAD!!',
    'You receive 143653 experience points.',
    'Unrecognized mystic shimmer appears.',
    '<4209/4209hp 110/110bp 1218mv 1470457881/29542119 -861 >[dusk]',
  ].join('\n');

  const res = parseMudStream(sample, 'Mage');
  assert.equal(res.hlistTopics.length, 2);
  assert.equal(res.hlistTopics[0].primaryKeyword, 'CREATE WATER');
  assert.deepEqual(res.hlistTopics[1].aliases, ['BACKSTAB', 'BS', 'KICK', 'KILL', 'MURDER']);
  assert.equal(res.slistSkills.length, 2);
  assert.equal(res.slistSkills[1].name, 'magic missile');
  assert.equal(res.unknownLines.length, 1);
  assert.equal(res.unknownLines[0].plain, 'Unrecognized mystic shimmer appears.');
  assert.ok(res.latestVitals);
  assert.equal(res.latestVitals.inCombat, true);
  assert.equal(res.latestVitals.alignment, -861);
  assert.equal(res.latestVitals.resourceType, 'bp');
});

test('evaluateBpSafety enforces fatal Demon/Vampire bp floors', () => {
  assert.equal(evaluateBpSafety('Demon', 'bp', 110, 110).status, 'ok');
  assert.equal(evaluateBpSafety('Demon', 'bp', 30, 110).status, 'refill_needed');
  assert.equal(evaluateBpSafety('Vampire', 'bp', 12, 110).status, 'critical_flee');
  assert.equal(evaluateBpSafety('Mage', 'm', 0, 100).status, 'ok');
});

test('evaluateAlignmentSafety and checkVnumCollision detect boundaries and reused vnums', () => {
  assert.equal(evaluateAlignmentSafety(-861, -1000, -350).status, 'ok');
  assert.equal(evaluateAlignmentSafety(-380, -1000, -350).status, 'drifting');
  assert.equal(evaluateAlignmentSafety(-100, -1000, -350).status, 'out_of_range');

  const col = checkVnumCollision(1716, 'Dark Reef', 'Ocean', [
    { roomKey: '1716::Temple Square::Midgaard', vnum: 1716, title: 'Temple Square', area: 'Midgaard' },
  ]);
  assert.equal(col.collisionWith, '1716::Temple Square::Midgaard');
});
