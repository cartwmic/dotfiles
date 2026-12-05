// The plain-English text of a burn reading (the token-burn steward reads it on a wake). Pure. Every number is shown with its working, so the lead and Michael can check it by hand.
import type { AccountBurn, BurnResult } from './burn-rate.ts';

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** A number with at most `places` decimals and no trailing zeros: 5.22, 67, 12.8. */
export const num = (n: number, places = 1): string => String(Number(n.toFixed(places)));
/** 08:20Z Nov 24 */
export function when(isoTime: string): string {
  // To the nearest minute: the provider's reset times carry a fraction of a second either side of the minute.
  const d = new Date(Math.round(Date.parse(isoTime) / 60_000) * 60_000);
  const pad = (n: number): string => String(n).padStart(2, '0');
  return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}Z ${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}`;
}
/** 18:20Z */
const clock = (isoTime: string): string => when(isoTime).split(' ')[0]!;

function accountLine(a: AccountBurn): string {
  if (!a.readable) return `${a.name}: not readable (${a.note}). It is left out of the pool, and the projection counts it as giving nothing.`;
  const parts = [`${num(a.left!)}% left.`];
  if (a.rate === null || a.basis === null) {
    parts.push('No rate yet: it needs at least 1 hour of readings since its last reset.');
  } else {
    const b = a.basis;
    parts.push(`Rate ${num(a.rate, 2)} points an hour (${num(b.fromLeft)}% at ${clock(b.fromAt)} → ${num(b.toLeft)}% at ${clock(b.toAt)}: ${num(b.points)} points ÷ ${num(b.hours, 2)} hours).`);
    if (a.hoursLeft === null) parts.push('It used nothing in that time, so it does not run out.');
    else parts.push(`Runs out in ${num(a.hoursLeft)} hours (${num(a.left!)} ÷ ${num(a.rate, 2)}), about ${when(a.runOutAt!)}.`);
  }
  if (a.resetsAt === null) parts.push('The provider gave no reset time.');
  else parts.push(`Resets ${when(a.resetsAt)}.`);
  if (a.shortByHours !== null) parts.push(`Short by ${num(a.shortByHours)} hours.`);
  else if (a.hoursLeft !== null && a.resetsAt !== null) parts.push('It resets before it runs out.');
  return `${a.name}: ${parts.join(' ')}`;
}

export interface TextOptions {
  /** 'gap': the 30-minute check woke the steward for a new gap. 'daily': the morning reading. */
  mode: 'gap' | 'daily';
}

export function burnText(result: BurnResult, options: TextOptions): string {
  const lines: string[] = [];
  lines.push(options.mode === 'gap'
    ? `Weekly-limit gap found at ${when(result.at)}. Check the reading below and report the gap.`
    : `Daily weekly-limit reading at ${when(result.at)}.`);
  lines.push('');
  for (const a of result.accounts) lines.push(accountLine(a));
  lines.push('');
  const pool = result.pool;
  if (pool === null) {
    lines.push('No chosen account could be read, so there is no projection and nothing to act on.');
  } else {
    const rated = result.accounts.filter((a) => a.readable && a.rate !== null);
    if (pool.rate === null) lines.push('Pool rate: none yet, because no readable account has an hour of history.');
    else lines.push(`Pool rate: ${rated.map((a) => `${a.name} ${num(a.rate!, 2)}`).join(' + ')} = ${num(pool.rate, 2)} points an hour.`);
    if (pool.gap === null) {
      const resets = result.accounts.flatMap((a) => (a.readable && a.resetsAt !== null ? [a.resetsAt] : [])).sort();
      const latest = resets.length > 0 ? ` (${when(resets[resets.length - 1]!)})` : '';
      lines.push(pool.rate === null
        ? `No gap yet: some account has room now, and with no rate there is nothing to project forward to the latest known reset${latest}.`
        : `No gap: at that rate some account has room up to the latest known reset${latest}. The walk spends the pool rate on one account at a time, the soonest reset first, and gives an account 100 points back at its reset.`);
    } else if (pool.gap.end === null) {
      lines.push(`Gap: every account is empty from ${when(pool.gap.start)} and no reset time is known.`);
    } else {
      lines.push(`Gap: every account is empty from ${when(pool.gap.start)} until ${when(pool.gap.end)}, ${num(pool.gap.hours!)} hours with no account to run on. The walk spends the pool rate on one account at a time, the soonest reset first, and gives an account 100 points back at its reset.`);
    }
    if (pool.gap !== null && pool.leftOut.length > 0) lines.push(`Not certain: not readable and counted as giving nothing: ${pool.leftOut.join(', ')}.`);
    const cut = pool.neededCut;
    if (cut !== null && pool.gap !== null && pool.gap.end !== null) {
      if (cut.cut === null) {
        lines.push(`Needed cut: the gap is there at any rate (${cut.maxRate === 0 ? 'every counted account is empty now' : 'no rate is known'}), so no cut closes it.`);
      } else {
        const simple = cut.hoursToReset !== null && cut.hoursToReset > 0 ? cut.leftTotal / cut.hoursToReset : null;
        const how = simple !== null && Math.abs(simple - cut.maxRate) <= 0.005 * Math.max(cut.maxRate, 1e-9)
          ? `${num(cut.leftTotal)} points left ÷ ${num(cut.hoursToReset!)} hours to ${when(pool.gap.end)} = ${num(cut.maxRate, 2)}`
          : `found by walking the accounts forward in time, to ${when(pool.gap.end)}`;
        lines.push(`Needed cut: the largest pool rate with no empty moment before ${when(pool.gap.end)} is ${num(cut.maxRate, 2)} points an hour (${how}). Cut = 1 − ${num(cut.maxRate, 2)} ÷ ${num(pool.rate!, 2)} = ${num(cut.cut * 100, 0)}%.`);
      }
    }
  }
  return lines.join('\n');
}
