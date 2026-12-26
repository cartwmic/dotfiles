// The provider meters an account, not individual jobs. Apportion each observed
// increase by active turn time, including chats and reviews in the denominator.
import { sameReset } from "./burn-rate.ts";
import type { HistoryLine } from "./burn-rate.ts";
import type { Judged } from "./allowances.ts";

const HOUR = 3_600_000;
export type Kind = "lead" | "player";
export interface Turn {
  id: string;
  kind: Kind | "other";
  start: number;
  end: number | null;
  finished: boolean;
  history: number | null;
  movable: boolean;
  priorMs?: number;
}
export function pool(driver: string, model: string) {
  return driver === "antigravity" && /^(claude|gpt)-/.test(model) ? "antigravity/Claude and GPT" : driver;
}
export function account(a: Judged) {
  return a.scope ? a.driver + "/" + a.scope : a.driver!;
}
const overlap = (t: Turn, a: number, b: number) => Math.max(0, Math.min(t.end ?? b, b) - Math.max(t.start, a));

export function forecast(a: Judged, turns: Turn[], history: HistoryLine[], now: number) {
  const at = Date.parse(a.readingAt!);
  const reset = Date.parse(a.expected?.resetsAt ?? a.resetsAt!);
  const remaining = Math.max(0, a.left! - (a.expected?.keep ?? a.heldBack ?? 0));
  const hours = (reset - now) / HOUR;
  const rate = Math.min(a.mayUsePerHour ?? 0, remaining / hours);
  const samples = history
    .filter((h) => h.account === a.key && h.usedPercent != null && Date.parse(h.at) <= at)
    .sort((x, y) => Date.parse(x.at) - Date.parse(y.at));
  const jobs = new Map<string, { turn: Turn; first: number; points: number; ms: number; calls: number; seen: boolean }>();
  for (const turn of turns) {
    const job = jobs.get(turn.id) ?? { turn, first: turn.start, points: 0, ms: 0, calls: 0, seen: false };
    if (turn.start >= job.turn.start) job.turn = turn;
    job.ms += overlap(turn, 0, now);
    job.calls++;
    jobs.set(turn.id, job);
  }
  let reflectedAt = 0;
  let points = 0,
    runtime = 0,
    sessionPoints = 0,
    weekPoints = 0;
  for (let i = 1; i < samples.length; i++) {
    const prev = samples[i - 1]!,
      next = samples[i]!;
    const delta = next.usedPercent! - prev.usedPercent!;
    if (delta > 0 || !sameReset(prev.resetsAt, next.resetsAt) || delta < -1) reflectedAt = Date.parse(next.at);
    if (!sameReset(prev.resetsAt, next.resetsAt) || delta < 0) continue;
    const from = Date.parse(prev.at),
      to = Date.parse(next.at);
    const active = turns.filter((t) => t.start < to && (t.end ?? now) > from);
    const total = active.reduce((sum, t) => sum + overlap(t, from, to), 0);
    if (!total) continue;
    points += delta;
    runtime += total;
    for (const t of active) {
      const job = jobs.get(t.id)!;
      job.points += (delta * overlap(t, from, to)) / total;
      job.seen = true;
    }
    if (
      prev.sessionLeft != null &&
      next.sessionLeft != null &&
      sameReset(prev.sessionResetsAt, next.sessionResetsAt) &&
      prev.sessionLeft > next.sessionLeft &&
      delta > 0
    ) {
      sessionPoints += prev.sessionLeft - next.sessionLeft;
      weekPoints += delta;
    }
  }
  const price = runtime ? points / runtime : 0;
  const entries = [...jobs.values()];
  function estimate(kind: Kind) {
    const done = entries.filter(
      (j) => j.turn.kind === kind && j.turn.finished && j.turn.end != null && j.turn.end <= at && j.seen && j.first >= Date.parse(samples[0]!.at),
    );
    if (!done.length || !price) return null;
    const ms = done.reduce((sum, j) => sum + j.ms, 0) / done.length;
    const cost = done.reduce((sum, j) => sum + j.points, 0) / done.length || ms * price;
    return { ms, cost, count: done.length };
  }
  const estimates = { lead: estimate("lead"), player: estimate("player") };
  // Charge unobserved work even if it finished or crossed a reset. The recent
  // rate already includes measured turns, so never charge their full cost twice.
  const unmetered = turns.reduce((sum, t) => sum + overlap(t, at, now) * price, 0);
  function pendingCost() {
    let pending = unmetered;
    for (const { turn, ms } of entries) {
      if (turn.finished || turn.kind === "other" || (turn.end != null && turn.end <= at)) continue;
      const estimate = estimates[turn.kind];
      if (!estimate) {
        pending = Infinity;
        break;
      }
      // An overlong turn is still spending. Carry its observed cost per
      // active hour until the next reading instead of assuming it is done.
      pending += estimate.cost * Math.max(0, 1 - (ms + (turn.priorMs ?? 0)) / estimate.ms);
    }
    return pending;
  }
  function recentRate() {
    const activeRate = entries.reduce((sum, { turn, ms }) => {
      if (turn.end || turn.finished || turn.kind === "other") return sum;
      const q = estimates[turn.kind];
      return q && ms + (turn.priorMs ?? 0) >= q.ms ? sum + (HOUR * q.cost) / q.ms : sum;
    }, 0);
    return Math.max(activeRate, a.perHour ?? a.range?.perHour ?? 0);
  }
  const short = a.sessionLeft != null;
  const sessionHours = short ? (Date.parse(a.sessionResetsAt!) - now) / HOUR : Infinity;
  const shortRoom = short ? (weekPoints ? (a.sessionLeft! * weekPoints) / sessionPoints : 0) : Infinity;
  function room(cost: number, ms: number) {
    const recent = recentRate();
    const spare = rate - recent;
    if (!(hours > 0 && sessionHours > 0 && spare > 0 && cost > 0)) return -Infinity;
    // A finite job can run faster than the weekly pace. Allow one whole
    // quote, then space starts by its cost at the spare rate. Both windows
    // must still cover background use, unfinished work and the quote.
    const capacity = Math.max(cost, spare * Math.min(hours, sessionHours, ms / HOUR));
    return Math.min(remaining - recent * hours, shortRoom - (short ? recent * sessionHours : 0), capacity) - pendingCost() - cost;
  }
  return {
    key: account(a),
    reflectedAt,
    turns,
    at,
    rate,
    get recent() {
      return recentRate();
    },
    price,
    get pending() {
      return pendingCost();
    },
    now,
    jobs,
    estimates,
    room,
    measured: points,
    other: entries.filter((j) => j.turn.kind === "other").reduce((n, j) => n + j.points, 0),
  };
}
export type Forecast = ReturnType<typeof forecast>;

// Borrow duration, never points, across plans. An account without a local
// role sample pays its own measured price for the observed role duration.
// count=0 distinguishes these initial estimates from local measurements.
export function fillEstimates(accounts: Forecast[]) {
  for (const kind of ["lead", "player"] as const) {
    const samples = accounts.flatMap((a) => (a.estimates[kind]?.count ? [a.estimates[kind]!] : []));
    const count = samples.reduce((n, q) => n + q.count, 0);
    if (!count) continue;
    const ms = samples.reduce((n, q) => n + q.ms * q.count, 0) / count;
    for (const a of accounts) {
      if (!a.estimates[kind] && a.price > 0) a.estimates[kind] = { ms, cost: ms * a.price, count: 0 };
    }
  }
}

export function nextSlot(a: Forecast, cost: number, start: number) {
  return start + (HOUR * cost) / (a.rate - a.recent);
}

export function choose(accounts: Forecast[], kind: Kind) {
  return accounts
    .flatMap((a) => {
      const quote = a.estimates[kind];
      if (!quote) return [];
      const spare = a.room(quote.cost, quote.ms);
      return spare >= 0 ? [{ key: a.key, quote, spare }] : [];
    })
    .sort((a, b) => b.spare - a.spare)[0];
}

// Compare hours of allowance, since a point on one plan is not a point on another.
export function nextMove(accounts: Forecast[], destinations = accounts) {
  return accounts
    .flatMap((source) => {
      const typical = source.estimates.lead;
      if (!typical || !(source.recent > source.rate && source.rate > 0)) return [];
      return [...source.jobs.values()].flatMap(({ turn, ms }) => {
        if (!turn.movable || turn.kind !== "lead" || turn.finished || !turn.end || !turn.history) return [];
        const fraction = 1 - (ms + (turn.priorMs ?? 0)) / typical.ms;
        // Do not move a lead with less than one normal turn of work left.
        if (fraction * typical.ms <= turn.end - turn.start) return [];
        const saved = fraction * typical.cost;
        return destinations.flatMap((dest) => {
          const quote = dest.estimates.lead;
          if (dest === source || !quote || dest.rate <= 0) return [];
          const histories = [...dest.jobs.values()].filter((j) => j.turn.kind === "lead" && j.turn.finished && j.turn.history);
          const tokens = histories.reduce((n, j) => n + j.turn.history!, 0);
          if (!tokens) return [];
          // Equivalent cost of reloading one context, scaled by the observed
          // history size and points per turn on the receiving account.
          const reload = (turn.history * histories.reduce((n, j) => n + j.points / j.calls, 0)) / tokens;
          const cost = fraction * quote.cost + reload;
          const gain = saved / source.rate - reload / dest.rate;
          if (!(gain > 0 && dest.room(cost, fraction * quote.ms) >= 0)) return [];
          return [{ id: turn.id, from: source.key, to: dest.key, history: turn.history, saved, reload, cost, gain }];
        });
      });
    })
    .sort((a, b) => b.gain - a.gain)[0];
}

type Move = NonNullable<ReturnType<typeof nextMove>> & { at: string };

export function availableAccounts(accounts: Forecast[], starts: { key: string; at: string }[], move?: Move, next: Record<string, number> = {}) {
  return accounts.filter(
    (a) =>
      (next[a.key] ?? 0) <= a.now &&
      !starts.some((s) => s.key === a.key && Date.parse(s.at) >= a.reflectedAt) &&
      !(move?.to === a.key && Date.parse(move.at) >= a.reflectedAt),
  );
}

export function measuredTurn(move: Move, src: Forecast, dest: Forecast) {
  const turns = dest.turns.filter((t) => t.id === move.id && t.start >= Date.parse(move.at));
  if (!turns.length || turns.some((t) => !t.end || Math.min(src.at, dest.at) <= t.end!)) return;
  return turns.reduce((n, t) => n + t.end! - t.start, 0);
}

export function assessHandoff(move: Move, src: Forecast, dest: Forecast, ms: number, uncached: number | undefined, repeated: number) {
  const saved = Math.min(move.saved, ms * src.price);
  const spent = ms * dest.price;
  const reloaded = uncached == null ? null : Math.min(uncached, move.history);
  const loss = reloaded === null ? null : Math.min(spent, (move.reload * reloaded) / move.history + repeated * spent);
  let stopped: string | undefined;
  if (loss === null || !Number.isFinite(loss) || !spent || !saved) stopped = "Moves stopped: missing cache or usage reading for the last handoff";
  else if (loss * src.rate >= saved * dest.rate) stopped = "Moves stopped: reloading history and repeating work cost at least the estimated relief";
  return { saved, spent, reloaded, loss, stopped };
}
