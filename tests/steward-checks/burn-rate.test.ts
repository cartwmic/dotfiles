// The burn-rate calculation and its text, as a table of cases. Pure: no clock, no files, no hub. Ported from the coordinator's burn-rate.test.ts (node:test instead of vitest).
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { burnRate } from '../../dot_local/share/steward-checks/burn-rate.ts';
import type { AccountReading, BurnInput, HistoryLine } from '../../dot_local/share/steward-checks/burn-rate.ts';
import { burnText } from '../../dot_local/share/steward-checks/burn-text.ts';
import { close, match } from './helpers.ts';

const NOV25_0200 = '2026-11-25T02:00:00.000Z';
const NOV26_2000 = '2026-11-26T20:00:00.000Z';
const NOV28_0200 = '2026-11-28T02:00:00.000Z';

const used = (name: string, usedPercent: number, resetsAt: string | null): AccountReading => ({ name, usedPercent, resetsAt });
const seen = (account: string, at: string, usedPercent: number, resetsAt: string | null): HistoryLine => ({ at, account, usedPercent, resetsAt });
const run = (over: Partial<BurnInput> & Pick<BurnInput, 'now' | 'readings'>): ReturnType<typeof burnRate> =>
  burnRate({ accounts: over.readings.map((r) => r.name), history: [], ...over });
const at = (time: string): Date => new Date(`2026-11-23T${time}:00.000Z`);

describe('burnRate: one account', () => {
  it('no history: there is no rate, no run-out and no gap while it has room', () => {
    const r = run({ now: at('19:29'), readings: [used('C', 33, NOV25_0200)] });
    match(r.accounts[0], { readable: true, left: 67, rate: null, basis: null, note: 'not enough history', hoursLeft: null, runOutAt: null, shortByHours: null });
    match(r.pool, { rate: null, gap: null, neededCut: null });
    assert.equal(r.key, null);
  });

  it('under an hour of history: not enough history, and no projection', () => {
    const r = run({ now: at('19:29'), readings: [used('C', 33, NOV25_0200)], history: [seen('C', '2026-11-23T18:40:00.000Z', 27, NOV25_0200)] });
    match(r.accounts[0], { rate: null, note: 'not enough history' });
    assert.equal(r.pool!.gap, null);
  });

  it('a steady rate: 6 points over 1.15 hours is 5.22 an hour; it runs out before its reset and is short by the hours between', () => {
    const r = run({ now: at('19:29'), readings: [used('C', 33, NOV25_0200)], history: [seen('C', '2026-11-23T18:20:00.000Z', 27, NOV25_0200)] });
    const c = r.accounts[0]!;
    assert.deepStrictEqual(c.basis, { fromAt: '2026-11-23T18:20:00.000Z', fromLeft: 73, toAt: '2026-11-23T19:29:00.000Z', toLeft: 67, points: 6, hours: 1.15 });
    close(c.rate, 6 / 1.15, 9);
    close(c.hoursLeft, 67 / (6 / 1.15), 9);
    assert.equal(c.runOutAt, '2026-11-24T08:19:30.000Z');
    close(c.shortByHours, 17.675, 3);
    // One account only: it is the whole pool, so its gap is the same.
    assert.deepStrictEqual(r.pool!.gap, { start: '2026-11-24T08:19:30.000Z', end: NOV25_0200, hours: 17.675 });
    assert.equal(r.key, `burn-gap:${NOV25_0200}`);
  });

  it('uses the oldest reading in the last 6 hours, not an older one', () => {
    const r = run({
      now: at('19:29'),
      readings: [used('C', 33, NOV25_0200)],
      history: [seen('C', '2026-11-23T10:00:00.000Z', 1, NOV25_0200), seen('C', '2026-11-23T14:00:00.000Z', 21, NOV25_0200), seen('C', '2026-11-23T18:20:00.000Z', 27, NOV25_0200)],
    });
    // 14:00 is 5.49 hours back: 12 points over 5.4833 hours.
    assert.equal(r.accounts[0]!.basis!.fromAt, '2026-11-23T14:00:00.000Z');
    close(r.accounts[0]!.rate, 12 / (5 + 29 / 60), 9);
  });

  it('with recentTargetHours: picks the newest usable reading at least recentTargetHours old, falling back to oldest >= leastHistoryHours', () => {
    const history = [
      seen('C', '2026-11-23T14:29:00.000Z', 10, NOV25_0200), // 5h back (old burst)
      seen('C', '2026-11-23T17:29:00.000Z', 30, NOV25_0200), // 2h back (>= 1.5h)
      seen('C', '2026-11-23T18:29:00.000Z', 32, NOV25_0200), // 1h back (< 1.5h)
    ];
    const recent = run({ now: at('19:29'), readings: [used('C', 33, NOV25_0200)], history, lookBackHours: 6, recentTargetHours: 1.5, leastHistoryHours: 1 });
    assert.equal(recent.accounts[0]!.basis!.fromAt, '2026-11-23T17:29:00.000Z');
    close(recent.accounts[0]!.rate, 1.5, 9);

    // Only a 1.15h reading exists: falls back to oldest >= leastHistoryHours.
    const fallback = run({
      now: at('19:29'),
      readings: [used('C', 33, NOV25_0200)],
      history: [seen('C', '2026-11-23T18:20:00.000Z', 27, NOV25_0200)],
      lookBackHours: 6,
      recentTargetHours: 1.5,
      leastHistoryHours: 1,
    });
    assert.equal(fallback.accounts[0]!.basis!.fromAt, '2026-11-23T18:20:00.000Z');
    close(fallback.accounts[0]!.rate, 6 / 1.15, 9);

    // Respects a reset boundary inside the window: readings before the fall are never picked.
    const postReset = run({
      now: at('19:29'),
      readings: [used('C', 6, NOV25_0200)],
      history: [seen('C', '2026-11-23T16:29:00.000Z', 90, NOV25_0200), seen('C', '2026-11-23T18:20:00.000Z', 3, NOV25_0200)],
      lookBackHours: 6,
      recentTargetHours: 1.5,
      leastHistoryHours: 1,
    });
    assert.equal(postReset.accounts[0]!.basis!.fromAt, '2026-11-23T18:20:00.000Z');
    close(postReset.accounts[0]!.rate, 3 / 1.15, 9);
  });

  it('a reset inside the window: readings from before the reset are ignored (resetsAt moved)', () => {
    const r = run({
      now: at('19:29'),
      readings: [used('C', 6, '2026-12-02T02:00:00.000Z')],
      history: [seen('C', '2026-11-23T16:00:00.000Z', 90, NOV25_0200), seen('C', '2026-11-23T18:20:00.000Z', 3, '2026-12-02T02:00:00.000Z')],
    });
    match(r.accounts[0]!.basis, { fromLeft: 97, toLeft: 94, points: 3 });
    close(r.accounts[0]!.rate, 3 / 1.15, 9);
  });

  it('a reset inside the window: a fall in used with the same resetsAt also ends the usable history', () => {
    const r = run({
      now: at('19:29'),
      readings: [used('C', 6, NOV25_0200)],
      history: [seen('C', '2026-11-23T16:00:00.000Z', 90, NOV25_0200), seen('C', '2026-11-23T18:20:00.000Z', 3, NOV25_0200)],
    });
    assert.equal(r.accounts[0]!.basis!.fromAt, '2026-11-23T18:20:00.000Z');
  });

  it('a resetsAt that differs only by a fraction of a second is the same reset', () => {
    const r = run({ now: at('19:29'), readings: [used('C', 33, '2026-11-25T02:00:00.294Z')], history: [seen('C', '2026-11-23T18:20:00.000Z', 27, '2026-11-25T02:00:00.000Z')] });
    assert.notEqual(r.accounts[0]!.rate, null);
  });

  it('an account that uses nothing has a zero rate and never runs out', () => {
    const r = run({ now: at('19:29'), readings: [used('C', 40, NOV25_0200)], history: [seen('C', '2026-11-23T18:20:00.000Z', 40, NOV25_0200)] });
    match(r.accounts[0], { rate: 0, hoursLeft: null, runOutAt: null, shortByHours: null });
    assert.equal(r.pool!.gap, null);
  });

  it('an account that would run out after its reset is not short', () => {
    const r = run({ now: at('19:29'), readings: [used('C', 33, '2026-11-24T02:00:00.000Z')], history: [seen('C', '2026-11-23T18:20:00.000Z', 27, '2026-11-24T02:00:00.000Z')] });
    assert.equal(r.accounts[0]!.runOutAt, '2026-11-24T08:19:30.000Z');
    assert.equal(r.accounts[0]!.shortByHours, null);
    assert.equal(r.pool!.gap, null);
  });
});

describe('burnRate: the pool', () => {
  it('one account empty and one with room, no gap: the account with room carries the rate until the empty one resets', () => {
    // A: empty, resets Nov 24 12:00. C: 67 left at 5.22 an hour, resets Nov 24 02:00 (full again, 100 points last 19.2 hours, past A's reset).
    const A_SOON = '2026-11-24T12:00:00.000Z';
    const C_SOON = '2026-11-24T02:00:00.000Z';
    const r = run({
      now: at('19:29'),
      readings: [used('A', 100, A_SOON), used('C', 33, C_SOON)],
      history: [seen('A', '2026-11-23T18:20:00.000Z', 100, A_SOON), seen('C', '2026-11-23T18:20:00.000Z', 27, C_SOON)],
    });
    match(r.pool, { gap: null, neededCut: null });
    assert.equal(r.key, null);
  });

  it("today's case: A and B at 0 with resets Nov 26 and Nov 28, C at 67 left and falling 5.22 an hour: a gap from about 08:20Z Nov 24 to 02:00Z Nov 25 and a cut near 58%", () => {
    const r = run({
      now: at('19:29'),
      readings: [used('A', 100, NOV26_2000), used('B', 100, NOV28_0200), used('C', 33, NOV25_0200)],
      history: [seen('A', '2026-11-23T18:20:00.000Z', 100, NOV26_2000), seen('B', '2026-11-23T18:20:00.000Z', 100, NOV28_0200), seen('C', '2026-11-23T18:20:00.000Z', 27, NOV25_0200)],
    });
    close(r.pool!.rate, 6 / 1.15, 9);
    assert.deepStrictEqual(r.pool!.gap, { start: '2026-11-24T08:19:30.000Z', end: NOV25_0200, hours: 17.675 });
    close(r.pool!.neededCut!.hoursToReset, 30.5167, 3);
    assert.equal(r.pool!.neededCut!.leftTotal, 67);
    close(r.pool!.neededCut!.maxRate, 67 / (30 + 31 / 60), 3);
    close(r.pool!.neededCut!.cut, 0.579, 3);
    assert.equal(r.key, `burn-gap:${NOV25_0200}`);
    assert.deepStrictEqual(r.accounts.map((a) => [a.name, a.rate === null ? null : Math.round(a.rate * 100) / 100]), [['A', 0], ['B', 0], ['C', 5.22]]);
  });

  it('every account empty now: the gap starts now and no cut closes it', () => {
    const r = run({ now: at('19:29'), readings: [used('A', 100, NOV26_2000), used('B', 100, NOV28_0200)] });
    match(r.pool!.gap, { start: '2026-11-23T19:29:00.000Z', end: NOV26_2000 });
    close(r.pool!.gap!.hours, 72.5167, 3);
    match(r.pool!.neededCut, { maxRate: 0, cut: null });
    assert.equal(r.key, `burn-gap:${NOV26_2000}`);
  });

  it("a reset in the middle moves the gap later: the pool spends the soonest reset first, and an account is full again at its reset", () => {
    // Rate 5 an hour. A: 10 left, resets in 4 hours. B: 20 left, resets in 100 hours.
    // Without A's reset the pool would be empty at 6 hours. With it: A empties at 2 hours, B carries to 4 hours (10 left), A is full again, B empties at 6 hours, A carries 20 hours and is empty at 26 hours.
    const readings = [used('A', 90, '2026-11-23T23:29:00.000Z'), used('B', 80, '2026-11-27T23:29:00.000Z')];
    const history = [seen('A', '2026-11-23T18:29:00.000Z', 85, '2026-11-23T23:29:00.000Z'), seen('B', '2026-11-23T18:29:00.000Z', 80, '2026-11-27T23:29:00.000Z')];
    const r = run({ now: at('19:29'), readings, history });
    close(r.pool!.rate, 5, 9);
    assert.deepStrictEqual(r.pool!.gap, { start: '2026-11-24T21:29:00.000Z', end: '2026-11-27T23:29:00.000Z', hours: 74 });
    // A's 10 points are lost unless spent before its reset: at 1.25 an hour the pool just reaches B's reset (120 + 4 × 1.25 = 125 points over 100 hours).
    close(r.pool!.neededCut!.maxRate, 1.25, 3);
    close(r.pool!.neededCut!.cut, 0.75, 3);
  });

  it('a gap that starts before a reset the other account has: the gap ends at the first reset that gives room back', () => {
    // A: 20 left, reset in 30 hours. B: 20 left, reset in 40 hours. Rate 4 an hour: A empties at 5 hours, B carries 5 more and empties at 10 hours, then every account is empty until 30 hours.
    const readings = [used('A', 80, '2026-11-25T01:29:00.000Z'), used('B', 80, '2026-11-25T11:29:00.000Z')];
    const history = [seen('A', '2026-11-23T18:29:00.000Z', 76, '2026-11-25T01:29:00.000Z'), seen('B', '2026-11-23T18:29:00.000Z', 80, '2026-11-25T11:29:00.000Z')];
    const r = run({ now: at('19:29'), readings, history });
    close(r.pool!.rate, 4, 9);
    assert.deepStrictEqual(r.pool!.gap, { start: '2026-11-24T05:29:00.000Z', end: '2026-11-25T01:29:00.000Z', hours: 20 });
    // 40 points left ÷ 30 hours to the reset = 1.333 an hour: a cut of 1 − 1.333 ÷ 4 = 66.7%.
    close(r.pool!.neededCut!.maxRate, 40 / 30, 3);
    close(r.pool!.neededCut!.cut, 1 - 40 / 30 / 4, 3);
  });

  it('the key is the gap end rounded to the minute, so a fraction of a second in the reset does not change it', () => {
    const a = run({ now: at('19:29'), readings: [used('A', 100, '2026-11-26T20:00:00.294Z')] });
    const b = run({ now: at('19:59'), readings: [used('A', 100, '2026-11-26T19:59:59.900Z')] });
    assert.equal(a.key, 'burn-gap:2026-11-26T20:00:00.000Z');
    assert.equal(b.key, a.key);
  });
});

describe('burnRate: accounts that cannot be read', () => {
  it('an unreadable account is listed as not readable and left out of the pool, not counted as 0% or full', () => {
    const r = run({
      now: at('19:29'),
      readings: [{ name: 'A', failure: 'could not read (timed out)' }, used('C', 33, NOV25_0200)],
      history: [seen('C', '2026-11-23T18:20:00.000Z', 27, NOV25_0200)],
    });
    match(r.accounts[0], { name: 'A', readable: false, note: 'could not read (timed out)', left: null });
    match(r.pool, { counted: ['C'], leftOut: ['A'] });
    // The gap that remains is C's alone: A gives nothing in the projection.
    assert.notEqual(r.pool!.gap, null);
  });

  it('a chosen account the hub did not return is not readable', () => {
    const r = burnRate({ now: at('19:29'), accounts: ['A', 'C'], readings: [used('C', 33, NOV25_0200)], history: [] });
    match(r.accounts[0], { name: 'A', readable: false, note: 'not returned by the hub' });
  });

  it('none readable: no projection, no gap and no key (no wake from stale numbers)', () => {
    const r = run({ now: at('19:29'), readings: [{ name: 'A', failure: 'could not read (HTTP 500)' }, { name: 'B', failure: 'could not read (timed out)' }], history: [seen('A', '2026-11-23T18:20:00.000Z', 100, NOV26_2000)] });
    assert.equal(r.pool, null);
    assert.equal(r.key, null);
    assert.equal(r.accounts.every((a) => !a.readable), true);
  });

  it('readings of accounts that were not chosen are ignored', () => {
    const r = burnRate({ now: at('19:29'), accounts: ['C'], readings: [used('A', 100, NOV26_2000), used('C', 33, NOV25_0200)], history: [] });
    assert.deepStrictEqual(r.accounts.map((a) => a.name), ['C']);
  });
});

describe('burnText: the working of every number', () => {
  const today = run({
    now: at('19:29'),
    readings: [used('A', 100, NOV26_2000), used('B', 100, NOV28_0200), used('C', 33, NOV25_0200)],
    history: [seen('A', '2026-11-23T18:20:00.000Z', 100, NOV26_2000), seen('B', '2026-11-23T18:20:00.000Z', 100, NOV28_0200), seen('C', '2026-11-23T18:20:00.000Z', 27, NOV25_0200)],
  });

  it("today's case reads as the lead needs it: each account's working, the pool, the gap and the cut", () => {
    const text = burnText(today, { mode: 'gap' });
    assert.ok((text).includes('Weekly-limit gap found at 19:29Z Nov 23.'));
    assert.ok((text).includes('C: 67% left. Rate 5.22 points an hour (73% at 18:20Z → 67% at 19:29Z: 6 points ÷ 1.15 hours). Runs out in 12.8 hours (67 ÷ 5.22), about 08:20Z Nov 24. Resets 02:00Z Nov 25. Short by 17.7 hours.'));
    assert.ok((text).includes('A: 0% left. Rate 0 points an hour (0% at 18:20Z → 0% at 19:29Z: 0 points ÷ 1.15 hours). It used nothing in that time, so it does not run out. Resets 20:00Z Nov 26.'));
    assert.ok((text).includes('Pool rate: A 0 + B 0 + C 5.22 = 5.22 points an hour.'));
    assert.ok((text).includes('Gap: every account is empty from 08:20Z Nov 24 until 02:00Z Nov 25, 17.7 hours'));
    assert.ok((text).includes('Needed cut: the largest pool rate with no empty moment before 02:00Z Nov 25 is 2.2 points an hour (67 points left ÷ 30.5 hours to 02:00Z Nov 25 = 2.2). Cut = 1 − 2.2 ÷ 5.22 = 58%.'));
    assert.ok(!text.includes('workstream'), 'the text no longer reads a workstream list');
    assert.ok(!text.includes('ledger'), 'the text no longer points at the coordinator ledger');
    assert.ok(text.endsWith('Cut = 1 − 2.2 ÷ 5.22 = 58%.'), 'the reading ends with the cut');
  });

  it('the daily reading says so', () => {
    const text = burnText(today, { mode: 'daily' });
    assert.ok((text).includes('Daily weekly-limit reading at 19:29Z Nov 23.'));
  });

  it('a gap with an unreadable account says the projection counts it as giving nothing', () => {
    const r = run({ now: at('19:29'), readings: [{ name: 'A', failure: 'could not read (timed out)' }, used('C', 33, NOV25_0200)], history: [seen('C', '2026-11-23T18:20:00.000Z', 27, NOV25_0200)] });
    const text = burnText(r, { mode: 'gap' });
    assert.ok((text).includes('A: not readable (could not read (timed out)). It is left out of the pool, and the projection counts it as giving nothing.'));
    assert.ok((text).includes('Not certain: not readable and counted as giving nothing: A.'));
  });

  it('no readable account and no history are said plainly', () => {
    const none = run({ now: at('19:29'), readings: [{ name: 'A', failure: 'x' }] });
    assert.ok((burnText(none, { mode: 'daily' })).includes('No chosen account could be read, so there is no projection and nothing to act on.'));
    const noHistory = run({ now: at('19:29'), readings: [used('C', 33, NOV25_0200)] });
    const text = burnText(noHistory, { mode: 'daily' });
    assert.ok((text).includes('No rate yet: it needs at least 1 hour of readings since its last reset.'));
    assert.ok((text).includes('Pool rate: none yet'));
  });
});
