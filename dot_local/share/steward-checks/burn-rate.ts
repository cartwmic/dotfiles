// The weekly-limit burn rate of the chosen accounts, and the first moment every one of them is empty (the token-efficiency lead's check). Pure: no I/O, no clock, no daemon imports. The caller gives the time,
// the chosen account names, the current Weekly reading of each and the history lines it kept; this gives each account's rate, run-out and short-by, the pool's first gap and the cut that would close it.
//
// How the numbers are made (the text the lead reads shows the same working):
// - rate: (used now − used at the oldest history reading in the last 6 hours, or `lookBackHours`) ÷ the hours between. Readings from before the account's last reset (its resetsAt differs, or used fell) are ignored. Under 1 hour of history (or `leastHistoryHours`): no rate.
// - hours left = left ÷ rate; run-out = now + hours left; short by = resetsAt − run-out when the run-out comes first.
// - pool: the rates of all readable accounts are added and spent on one account at a time, the soonest reset first (the proxy's order). An account gets 100 points back at its resetsAt. The walk stops at the latest known reset.
//   The first moment every account is at 0 is the gap, and it ends at the next reset.
// - needed cut: the largest pool rate that gets to the gap-ending reset with no empty moment, and 1 − that ÷ the current pool rate.

const HOUR_MS = 3_600_000;
const LOOK_BACK_HOURS = 6;
const LEAST_HISTORY_HOURS = 1;
/** Two resetsAt values this close are the same reset (the provider's fraction of a second can move between reads); a real reset moves the time by days. */
const SAME_RESET_MS = 5 * 60_000;
/** A gap shorter than this is float noise at a reset boundary, not a gap. */
const MIN_GAP_MS = 5;
const EMPTY = 1e-9;

/** The current Weekly (all models) reading of one account, or why it could not be read. */
export type AccountReading =
  | { name: string; usedPercent: number; resetsAt: string | null; failure?: undefined }
  | { name: string; failure: string };

/** One kept line of the history: a reading, or a failure, of one account. */
export interface HistoryLine { sessionLeft?: number; sessionResetsAt?: string | null; at: string; account: string; usedPercent?: number; resetsAt?: string | null; failure?: string }

export interface BurnInput {
  now: Date;
  /** The chosen account names. A name with no reading counts as not readable. */
  accounts: readonly string[];
  readings: readonly AccountReading[];
  history: readonly HistoryLine[];
  /** How far back a rate looks; default 6. */
  lookBackHours?: number;
  /** When set, pick the newest usable reading at least this many hours old (within `lookBackHours`), falling back to the oldest reading at least `leastHistoryHours` old. */
  recentTargetHours?: number;
  /** The least hours of readings a rate needs; default 1. */
  leastHistoryHours?: number;
  /** A fall larger than this ends the look-back (a reset); default 1e-9. */
  resetFall?: number;
}

/** The two readings a rate is made from. `left` values are points left (100 − used). */
export interface RateBasis { fromAt: string; fromLeft: number; toAt: string; toLeft: number; points: number; hours: number }

export interface AccountBurn {
  name: string;
  readable: boolean;
  /** Why it is not readable, or why it has no rate ('not enough history'); null otherwise. */
  note: string | null;
  usedPercent: number | null;
  left: number | null;
  resetsAt: string | null;
  /** Points an hour; null when there is no rate. */
  rate: number | null;
  basis: RateBasis | null;
  hoursLeft: number | null;
  runOutAt: string | null;
  /** Hours between the run-out and the reset, when it runs out first; else null. */
  shortByHours: number | null;
}

export interface Gap { start: string; end: string | null; hours: number | null }
export interface NeededCut {
  /** The largest pool rate (points an hour) that reaches the gap-ending reset with no empty moment. */
  maxRate: number;
  /** 1 − maxRate ÷ the current pool rate, 0..1; null when the pool has no rate. */
  cut: number | null;
  /** Hours from now to the gap-ending reset; null when no reset is known. */
  hoursToReset: number | null;
  /** The points still left in every counted account, added. */
  leftTotal: number;
}
export interface PoolBurn {
  /** The rates of the readable accounts that have one, added; null when none has one. */
  rate: number | null;
  /** The readable accounts counted in the pool. */
  counted: string[];
  /** The accounts left out because they could not be read: the projection counts them as giving nothing. */
  leftOut: string[];
  gap: Gap | null;
  neededCut: NeededCut | null;
}
export interface BurnResult {
  at: string;
  accounts: AccountBurn[];
  /** Null when no chosen account is readable: there is no projection. */
  pool: PoolBurn | null;
  /** `burn-gap:<gap end ISO>` while there is a gap; null otherwise. */
  key: string | null;
}

const iso = (ms: number): string => new Date(ms).toISOString();
const ms = (text: string | null | undefined): number | null => {
  if (text === null || text === undefined) return null;
  const t = Date.parse(text);
  return Number.isNaN(t) ? null : t;
};
export const sameReset = (a: string | null | undefined, b: string | null | undefined): boolean => {
  const x = ms(a);
  const y = ms(b);
  if (x === null || y === null) return x === y;
  return Math.abs(x - y) < SAME_RESET_MS;
};

/** The rate of one account from its history and current reading. Without `recentTargetMs`, uses the oldest usable reading in the look-back; with `recentTargetMs`, uses the newest usable reading at least `recentTargetMs` old (falling back to the oldest reading at least `leastMs` old). */
function rateOf(now: number, current: { usedPercent: number; resetsAt: string | null }, history: readonly HistoryLine[], lookBackMs: number, leastMs: number, resetFall: number, recentTargetMs?: number): { rate: number | null; basis: RateBasis | null; note: string | null } {
  const usable = history
    .filter((h) => typeof h.usedPercent === 'number' && ms(h.at) !== null && ms(h.at)! < now && ms(h.at)! >= now - lookBackMs)
    .sort((a, b) => ms(b.at)! - ms(a.at)!); // newest first
  let anchor: HistoryLine | undefined;
  let oldest: HistoryLine | undefined;
  let later = current.usedPercent;
  for (const line of usable) {
    // Before a reset: the reset moved, or used fell going forward by more than `resetFall`.
    if (!sameReset(line.resetsAt, current.resetsAt) || line.usedPercent! > later + resetFall) break;
    oldest = line;
    later = line.usedPercent!;
    if (recentTargetMs !== undefined && anchor === undefined && now - ms(line.at)! >= recentTargetMs) anchor = line;
  }
  const picked = recentTargetMs !== undefined ? (anchor ?? oldest) : oldest;
  if (picked === undefined || now - ms(picked.at)! < leastMs) return { rate: null, basis: null, note: 'not enough history' };
  const hours = (now - ms(picked.at)!) / HOUR_MS;
  const points = Math.max(0, current.usedPercent - picked.usedPercent!);
  return {
    rate: points / hours,
    basis: { fromAt: iso(ms(picked.at)!), fromLeft: 100 - picked.usedPercent!, toAt: iso(now), toLeft: 100 - current.usedPercent, points, hours },
    note: null,
  };
}

interface Sim { left: number; resetMs: number | null }

/** Spends `rate` points an hour on one account at a time, the soonest reset first, from `now`. Returns the first moment every account is empty with the next reset, or null when there is none before the latest known reset. */
function walk(start: readonly Sim[], rate: number, now: number): { start: number; end: number | null } | null {
  const accounts = start.map((a) => ({ ...a }));
  let t = now;
  for (let guard = 0; guard < 4 * accounts.length + 8; guard += 1) {
    for (const a of accounts) if (a.resetMs !== null && a.resetMs <= t) { a.left = 100; a.resetMs = null; }
    const resets = accounts.flatMap((a) => (a.resetMs === null ? [] : [a.resetMs]));
    const nextReset = resets.length === 0 ? undefined : Math.min(...resets);
    const room = accounts.filter((a) => a.left > EMPTY);
    if (room.length === 0) {
      if (nextReset !== undefined && nextReset - t < MIN_GAP_MS) { t = nextReset; continue; }
      return { start: t, end: nextReset ?? null };
    }
    if (nextReset === undefined) return null; // past the latest known reset: the walk stops
    const active = room.sort((a, b) => (a.resetMs ?? Infinity) - (b.resetMs ?? Infinity))[0]!;
    const emptyAt = rate > 0 ? t + (active.left / rate) * HOUR_MS : Infinity;
    const next = Math.min(emptyAt, nextReset);
    if (emptyAt <= nextReset) active.left = 0;
    else active.left -= (rate * (next - t)) / HOUR_MS;
    t = next;
  }
  return null;
}

/** The gap's end rounded to the minute, so a fraction of a second in the provider's reset time cannot make a new key. */
const keyTime = (endMs: number): string => iso(Math.round(endMs / 60_000) * 60_000);

export function burnRate(input: BurnInput): BurnResult {
  const now = input.now.getTime();
  const byName = new Map(input.readings.map((r) => [r.name, r]));
  const accounts: AccountBurn[] = [];
  const sims: Sim[] = [];
  const counted: string[] = [];
  const leftOut: string[] = [];
  let poolRate: number | null = null;

  for (const name of input.accounts) {
    const reading = byName.get(name);
    if (reading === undefined || reading.failure !== undefined) {
      accounts.push({ name, readable: false, note: reading === undefined ? 'not returned by the hub' : reading.failure!, usedPercent: null, left: null, resetsAt: null, rate: null, basis: null, hoursLeft: null, runOutAt: null, shortByHours: null });
      leftOut.push(name);
      continue;
    }
    const used = reading.usedPercent;
    const left = 100 - used;
    const resetMs = ms(reading.resetsAt);
    const resetsAt = resetMs === null ? null : iso(resetMs);
    const { rate, basis, note } = rateOf(
      now,
      { usedPercent: used, resetsAt },
      input.history.filter((h) => h.account === name),
      (input.lookBackHours ?? LOOK_BACK_HOURS) * HOUR_MS,
      (input.leastHistoryHours ?? LEAST_HISTORY_HOURS) * HOUR_MS,
      input.resetFall ?? 1e-9,
      input.recentTargetHours === undefined ? undefined : input.recentTargetHours * HOUR_MS,
    );
    let hoursLeft: number | null = null;
    let runOutAt: string | null = null;
    let shortByHours: number | null = null;
    if (rate !== null && rate > 0) {
      hoursLeft = left / rate;
      const runOut = now + hoursLeft * HOUR_MS;
      runOutAt = iso(runOut);
      if (resetMs !== null && resetMs > now && runOut < resetMs) shortByHours = (resetMs - runOut) / HOUR_MS;
    }
    accounts.push({ name, readable: true, note, usedPercent: used, left, resetsAt, rate, basis, hoursLeft, runOutAt, shortByHours });
    // A reset time at or before now is no known reset: the reading is taken as it is.
    sims.push({ left, resetMs: resetMs !== null && resetMs > now ? resetMs : null });
    counted.push(name);
    if (rate !== null) poolRate = (poolRate ?? 0) + rate;
  }

  if (counted.length === 0) return { at: iso(now), accounts, pool: null, key: null };

  const found = walk(sims, poolRate ?? 0, now);
  const gap: Gap | null = found === null ? null : { start: iso(found.start), end: found.end === null ? null : iso(found.end), hours: found.end === null ? null : (found.end - found.start) / HOUR_MS };

  let neededCut: NeededCut | null = null;
  if (found !== null) {
    const leftTotal = sims.reduce((sum, a) => sum + a.left, 0);
    const hoursToReset = found.end === null ? null : (found.end - now) / HOUR_MS;
    if (found.end !== null) {
      const end = found.end;
      const clear = (rate: number): boolean => { const g = walk(sims, rate, now); return g === null || g.start >= end - MIN_GAP_MS; };
      let maxRate = 0;
      if (clear(0)) {
        let lo = 0;
        let hi = poolRate ?? 0;
        if (clear(hi)) lo = hi;
        else for (let i = 0; i < 60; i += 1) { const mid = (lo + hi) / 2; if (clear(mid)) lo = mid; else hi = mid; }
        maxRate = lo;
      }
      neededCut = { maxRate, cut: poolRate === null || poolRate <= 0 ? null : Math.min(1, Math.max(0, 1 - maxRate / poolRate)), hoursToReset, leftTotal };
    }
  }

  const key = found === null ? null : `burn-gap:${found.end === null ? 'no-reset-known' : keyTime(found.end)}`;
  return { at: iso(now), accounts, pool: { rate: poolRate, counted, leftOut, gap, neededCut }, key };
}
