import { sameReset } from "./burn-rate.ts";
import type { HistoryLine } from "./burn-rate.ts";
import type { Judged } from "./allowances.ts";

const HOUR = 3_600_000;
export type Kind = "lead" | "player";
export interface Turn {
  id: string;
  turnId?: string;
  kind: Kind | "other";
  start: number;
  end: number | null;
  finished: boolean;
  standing?: boolean;
  priorMs?: number;
  movedAway?: boolean;
  created?: number;
  previousPool?: string;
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
  const samples = history
    .filter((h) => h.account === a.key && h.usedPercent != null && Date.parse(h.at) <= at)
    .sort((x, y) => Date.parse(x.at) - Date.parse(y.at));
  const turnPoints = new Map<string, number>();
  const jobs = new Map<
    string,
    { turn: Turn; first: number; points: number; ms: number; seen: boolean; partial: boolean }
  >();
  for (const turn of turns) {
    const job = jobs.get(turn.id) ?? { turn, first: turn.start, points: 0, ms: 0, seen: false, partial: false };
    if (turn.start >= job.turn.start) job.turn = turn;
    job.ms += overlap(turn, 0, now);
    jobs.set(turn.id, job);
  }
  let reflectedAt = samples.length ? Date.parse(samples[0]!.at) : at;
  let points = 0,
    runtime = 0,
    sessionPoints = 0,
    weekPoints = 0;
  for (let i = 1; i < samples.length; i++) {
    const prev = samples[i - 1]!,
      next = samples[i]!;
    let delta = next.usedPercent! - prev.usedPercent!;
    const to = Date.parse(next.at);
    if (!sameReset(prev.resetsAt, next.resetsAt) || delta < -1) {
      const old = Date.parse(prev.resetsAt ?? "");
      const deadline = old >= Date.parse(prev.at) && old <= to ? old : Date.parse(next.resetsAt ?? "") - 168 * HOUR;
      const known = deadline >= Date.parse(prev.at) && deadline <= to;
      const until = known ? deadline : to;
      for (const t of turns) if (overlap(t, reflectedAt, until)) jobs.get(t.id)!.partial = true;
      reflectedAt = until;
      if (!known) continue;
      delta = next.usedPercent!;
    }
    if (delta <= 0) continue;
    const from = reflectedAt;
    reflectedAt = to;
    const active = turns.filter((t) => t.start < to && (t.end ?? now) > from);
    const total = active.reduce((sum, t) => sum + overlap(t, from, to), 0);
    if (!total) continue;
    points += delta;
    runtime += total;
    for (const t of active) {
      const job = jobs.get(t.id)!;
      const charge = (delta * overlap(t, from, to)) / total;
      job.points += charge;
      if (t.turnId) turnPoints.set(t.turnId, (turnPoints.get(t.turnId) ?? 0) + charge);
      job.seen = true;
    }
    if (
      sameReset(prev.resetsAt, next.resetsAt) &&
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
      (j) =>
        j.turn.kind === kind &&
        j.turn.finished &&
        j.turn.end != null &&
        j.turn.end <= reflectedAt &&
        j.seen &&
        !j.partial &&
        !j.turn.priorMs &&
        (j.turn.created ?? j.first) >= Date.parse(samples[0]!.at),
    );
    if (!done.length || !price) return null;
    const ms = done.reduce((sum, j) => sum + j.ms, 0) / done.length;
    const cost = done.reduce((sum, j) => sum + j.points, 0) / done.length || ms * price;
    return { ms, cost, count: done.length };
  }
  const estimates = { lead: estimate("lead"), player: estimate("player") };
  const unmetered = turns.reduce((sum, t) => sum + overlap(t, reflectedAt, now) * price, 0);
  function pendingCost(horizon = hours) {
    let pending = unmetered;
    for (const { turn, ms, first } of entries) {
      if (turn.finished || turn.kind === "other" || turn.movedAway || turn.standing) continue;
      const est = estimates[turn.kind];
      if (!est) {
        pending = Infinity;
        break;
      }
      const fraction = ms ? ms / Math.max(now - first, ms) : 1;
      pending += price * Math.min(est.ms, fraction * Math.max(0, horizon) * HOUR);
    }
    return pending;
  }
  const short = a.sessionLeft != null;
  const fresh = a.driver === "antigravity" && a.sessionLeft === 100 && a.sessionResetsAt == null;
  const sessionEnd = fresh ? now + 5 * HOUR : short ? Date.parse(a.sessionResetsAt!) : Infinity;
  const sessionHours = (sessionEnd - now) / HOUR;
  const initial = a.driver !== "antigravity" ? 5 / 168 : a.scope === "Claude and GPT" ? 47.22 / 94.45 : 18 / 78.32;
  const shortRoom = short ? a.sessionLeft! * (weekPoints ? weekPoints / sessionPoints : initial) : Infinity;
  const observed = (at - Date.parse(samples[0]?.at ?? "")) / HOUR;
  const standing = observed > 0 ? entries.reduce((n, j) => n + (j.turn.standing ? j.points : 0), 0) / observed : 0;
  let reviewHold = 0;
  function reviewBudget(cost: number) {
    const weekly = remaining - pendingCost(hours) - reviewHold;
    const session = short ? shortRoom - pendingCost(sessionHours) - reviewHold : Infinity;
    const margin = Math.min(weekly / hours, short ? session / sessionHours : Infinity) - standing;
    const spare = Math.min(weekly - standing * hours, short ? session - standing * sessionHours : Infinity) - cost;
    return { standing, margin, spare };
  }
  return {
    key: account(a),
    usable: remaining > 0 && hours > 0 && sessionHours > 0 && shortRoom > 0,
    resetsAt: a.resetsAt,
    expires: Math.min(reset, sessionEnd),
    reflectedAt,
    turns,
    at,
    measuredRate: a.perHour ?? 0,
    price,
    now,
    turnPoints,
    estimates,
    reviewBudget,
    setReviewHold(pts: number) { reviewHold = pts; },
    get reviewHold() { return reviewHold; },
  };
}
export type Forecast = ReturnType<typeof forecast>;

export const reviewCost: Record<string, number> = { claudeAgent: 0.15, codex: 0.18, antigravity: 0.15 };
export type ReviewRule = "any-two" | "three";
type ReviewOptions = { changesPerHour?: number; leadCost?: number; prior?: string[] };

export function reviewBudgets(meters: Forecast[], writer: string, options: ReviewOptions = {}) {
  const { leadCost } = options;
  return ["codex", "antigravity", "claudeAgent"].flatMap(key => {
    const cost = reviewCost[key]!;
    const meter = meters.find(m => m.key === key && m.usable);
    if (!meter) return [];
    const charge = cost + (writer === key ? leadCost ?? 0 : 0);
    const budget = meter.reviewBudget(charge);
    const demand = (options.changesPerHour ?? 0) * cost;
    const recent = meter.measuredRate;
    const required = Math.max(recent, budget.standing + demand);
    return [{ key, cost, ...budget, recent, demand, required, fits: budget.spare >= 0, sustainable: budget.margin + budget.standing >= required }];
  });
}

export function reviewPlan(meters: Forecast[], rule: ReviewRule, writer: string, options: ReviewOptions = {}) {
  const prior = options.prior ?? [];
  const budgets = reviewBudgets(meters, writer, options);
  const ranked = budgets.filter(b => b.fits);
  const sustainable = ranked.filter(b => b.sustainable);
  const ordered = [...sustainable, ...ranked.filter(b => !b.sustainable)];
  const minimum = rule === "three" ? 3 : 2;
  const keepPrior = sustainable.length >= minimum ? sustainable : ranked;
  const accounts = [...new Set(prior.filter(key => keepPrior.some(b => b.key === key)))];
  for (const b of ordered) {
    if (accounts.length >= minimum) break;
    if (!accounts.includes(b.key)) accounts.push(b.key);
  }
  if (accounts.length < minimum) return null;
  if (!prior.length) for (const b of sustainable) if (!accounts.includes(b.key)) accounts.push(b.key);
  const spare = Math.min(...budgets.filter(b => accounts.includes(b.key)).map(b => b.spare));
  return { accounts, budgets, spare };
}

type Reserved = { id: string; reviews?: string[]; reported?: boolean };

export function reserveReviews(meters: Forecast[], starts: Reserved[], reviewTurns: (run: string) => string[]) {
  const held: Record<string, number> = {};
  for (const start of starts) {
    if (!start.reviews || start.reported) continue;
    const readers = new Set(start.id ? reviewTurns(start.id) : []);
    for (const key of start.reviews) {
      const meter = meters.find(m => m.key === key);
      let spent = 0;
      if (meter) {
        for (const id of readers) spent += meter.turnPoints.get(id) ?? 0;
        for (const turn of meter.turns) if (turn.turnId && readers.has(turn.turnId))
          spent += overlap(turn, meter.reflectedAt, meter.now) * meter.price;
      }
      held[key] = (held[key] ?? 0) + Math.max(0, reviewCost[key]! - spent);
    }
  }
  for (const meter of meters) meter.setReviewHold(held[meter.key] ?? 0);
  return held;
}
