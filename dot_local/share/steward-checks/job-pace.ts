// The provider meters an account, not individual jobs. Apportion each observed
// increase by active turn time, including chats and reviews in the denominator.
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

export function forecast(
  a: Judged,
  turns: Turn[],
  history: HistoryLine[],
  now: number,
  savedHistory?: HistoryLine[],
  savedExpected?: { expected: Record<string, { resetsAt: string; keep?: number; since?: string }>; expectedSince?: number },
) {
  const at = Date.parse(a.readingAt!);
  const reset = Date.parse(a.expected?.resetsAt ?? a.resetsAt!);
  const remaining = Math.max(0, a.left! - (a.expected?.keep ?? a.heldBack ?? 0));
  const hours = (reset - now) / HOUR;
  const rate = Math.min(a.mayUsePerHour ?? 0, remaining / hours);
  const samples = history
    .filter((h) => h.account === a.key && h.usedPercent != null && Date.parse(h.at) <= at)
    .sort((x, y) => Date.parse(x.at) - Date.parse(y.at));
  const turnPoints = new Map<string, number>();
  const jobs = new Map<
    string,
    { turn: Turn; first: number; points: number; ms: number; seen: boolean; partial: boolean; charges: { at: number; points: number }[] }
  >();
  for (const turn of turns) {
    const job = jobs.get(turn.id) ?? { turn, first: turn.start, points: 0, ms: 0, seen: false, partial: false, charges: [] };
    if (turn.start >= job.turn.start) job.turn = turn;
    job.ms += overlap(turn, 0, now);
    jobs.set(turn.id, job);
  }
  let reflectedAt = samples.length ? Date.parse(samples[0]!.at) : at,
    renewedAt = 0;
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
      // The old meter has no closing sample. Do not teach the picker
      // a whole-job cost from only one side of that gap.
      const old = Date.parse(prev.resetsAt ?? "");
      const deadline = old >= Date.parse(prev.at) && old <= to ? old : Date.parse(next.resetsAt ?? "") - 168 * HOUR;
      const known = deadline >= Date.parse(prev.at) && deadline <= to;
      // Without an exact reset time, only starts before the last old
      // reading are certainly old. Exclude the whole gap from training.
      renewedAt = known ? deadline : Date.parse(prev.at);
      const until = known ? deadline : to;
      for (const t of turns) if (overlap(t, reflectedAt, until)) jobs.get(t.id)!.partial = true;
      reflectedAt = until;
      if (!known) continue;
      delta = next.usedPercent!;
    }
    // Whole-point meters can stay flat across several turns. Assign the
    // eventual jump over all that work, not just the final polling interval.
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
      if (t.kind !== "other") job.charges.push({ at: to, points: charge });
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
  // Charge unobserved work even if it finished or crossed a reset. The recent
  // rate already includes measured turns, so never charge their full cost twice.
  const unmetered = turns.reduce((sum, t) => sum + overlap(t, reflectedAt, now) * price, 0);
  function pendingCost(horizon = hours, reserved = false) {
    let pending = unmetered;
    for (const { turn, ms, first } of entries) {
      if (turn.finished || turn.kind === "other" || turn.movedAway || (reserved && turn.standing)) continue;
      const estimate = estimates[turn.kind];
      if (!estimate) {
        pending = Infinity;
        break;
      }
      if (!reserved && turn.end == null) {
        // The launch forecast also counts long active turns in recentRate.
        const elapsed = ms + (turn.priorMs ?? 0);
        pending += estimate.cost * Math.max(0, 1 - elapsed / estimate.ms);
        continue;
      }
      const fraction = ms ? ms / Math.max(now - first, ms) : 1;
      pending += price * Math.min(estimate.ms, fraction * Math.max(0, horizon) * HOUR);
    }
    return pending;
  }
  function recentRate() {
    const activeRate = entries.reduce((sum, { turn, ms }) => {
      if (turn.end || turn.finished) return sum;
      if (turn.kind === "other") return sum + (a.perHour == null ? price * HOUR : 0);
      const q = estimates[turn.kind];
      return q && ms + (turn.priorMs ?? 0) >= q.ms ? sum + (HOUR * q.cost) / q.ms : sum;
    }, 0);
    return Math.max(activeRate, a.perHour ?? a.range?.perHour ?? 0);
  }
  const short = a.sessionLeft != null;
  // An unused Google window has no deadline until the first charge.
  // Reserve all five hours, including the projected cost of running work.
  const fresh = a.driver === "antigravity" && a.sessionLeft === 100 && a.sessionResetsAt == null;
  const sessionEnd = fresh ? now + 5 * HOUR : short ? Date.parse(a.sessionResetsAt!) : Infinity;
  const sessionHours = (sessionEnd - now) / HOUR;
  // Before the first pair use measured weekly points per session point.
  // Google Claude: Dec 26 meter change. Gemini: sum of the paired changes
  // from the earlier allowance log. Replace each with its own live ratio.
  // Without a measured conversion, budget one five-hour share of a week.
  const initial = a.driver !== "antigravity" ? 5 / 168 : a.scope === "Claude and GPT" ? 47.22 / 94.45 : 18 / 78.32;
  const shortRoom = short ? a.sessionLeft! * (weekPoints ? weekPoints / sessionPoints : initial) : Infinity;
  const observed = (at - Date.parse(samples[0]?.at ?? "")) / HOUR;
  const standing = observed > 0 ? entries.reduce((n, j) => n + (j.turn.standing ? j.points : 0), 0) / observed : 0;
  // Match pace-check's exact 3-day reflected-interval points/agent-hour ratio over the 2-hour window
  // (using the same 1-hour reset boundary and evaluating both with and without an unpersisted fresh sample).
  let historyRate2h = 0;
  const winStart = now - 2 * HOUR;
  const cutoff3d = now - 72 * HOUR;
  const hours2h = turns.reduce((sum, t) => sum + overlap(t, winStart, now), 0) / HOUR;
  function computePaceCheckRate2h(list: typeof samples): number {
    const valid = list.filter((s) => s.usedPercent != null && Date.parse(s.at) <= now);
    const in3d = valid.filter((s) => Date.parse(s.at) >= cutoff3d);
    const ws = in3d.length ? in3d : valid;
    if (ws.length < 2 || hours2h <= 0) return 0;
    let pts3d = 0;
    let runtime3dMs = 0;
    let reflected3d = Date.parse(ws[0]!.at);
    for (let i = 1; i < ws.length; i++) {
      const prev = ws[i - 1]!;
      const next = ws[i]!;
      const prevMs = Date.parse(prev.at);
      const nextMs = Date.parse(next.at);
      const delta = (next.usedPercent ?? 0) - (prev.usedPercent ?? 0);
      const prevReset = Date.parse(prev.resetsAt ?? "");
      const nextReset = Date.parse(next.resetsAt ?? "");
      const samePaceReset = Number.isFinite(prevReset) && Number.isFinite(nextReset) && Math.abs(prevReset - nextReset) <= HOUR;
      const resetChanged = !samePaceReset || delta < -1;
      if (resetChanged) {
        reflected3d = nextMs;
        if ((next.usedPercent ?? 0) > 0) {
          const activeMs = turns.reduce((sum, t) => sum + overlap(t, prevMs, nextMs), 0);
          if (activeMs > 0) {
            pts3d += next.usedPercent!;
            runtime3dMs += activeMs;
          }
        }
      } else if (delta > 0) {
        const activeMs = turns.reduce((sum, t) => sum + overlap(t, reflected3d, nextMs), 0);
        reflected3d = nextMs;
        if (activeMs > 0) {
          pts3d += delta;
          runtime3dMs += activeMs;
        }
      }
    }
    return pts3d > 0 && runtime3dMs > 0 ? (hours2h / 2) * (pts3d / (runtime3dMs / HOUR)) : 0;
  }
  const savedSamples = savedHistory
    ? savedHistory
        .filter((h) => h.account === a.key && h.usedPercent != null && Date.parse(h.at) <= at)
        .sort((x, y) => Date.parse(x.at) - Date.parse(y.at))
    : undefined;
  const savedRate2h = savedSamples ? computePaceCheckRate2h(savedSamples) : 0;
  let savedOverPace = false;
  if (savedSamples && savedSamples.length) {
    const savedLatest = savedSamples[savedSamples.length - 1]!;
    const rawSavedLeft = Math.max(0, 100 - (savedLatest.usedPercent ?? 0));
    const latestResetMs = Date.parse(savedLatest.resetsAt ?? "");
    let savedLeft = rawSavedLeft;
    let savedResetMs = latestResetMs;
    const rawExp =
      savedExpected?.expected[account(a)] ??
      savedExpected?.expected[a.driver] ??
      savedExpected?.expected[a.key] ??
      (a.expected && sameReset(savedLatest.resetsAt, a.resetsAt) ? { resetsAt: a.expected.resetsAt, keep: a.expected.keep ?? a.heldBack } : undefined);
    if (rawExp && Number.isFinite(latestResetMs)) {
      const expResetMs = Date.parse(rawExp.resetsAt);
      const inWeek = Number.isFinite(expResetMs) && expResetMs < latestResetMs && expResetMs > latestResetMs - 7 * 24 * HOUR;
      if (inWeek) {
        const sinceMs = rawExp.since ? Date.parse(rawExp.since) : (savedExpected?.expectedSince ?? expResetMs);
        const saved3d = savedSamples.filter((s) => Date.parse(s.at) >= cutoff3d);
        const renewSamples = saved3d.length ? saved3d : savedSamples;
        let peak = 0;
        let renewed = false;
        for (const s of renewSamples) {
          const st = Date.parse(s.at);
          if (st < sinceMs) peak = s.usedPercent ?? 0;
          else {
            if (peak > (s.usedPercent ?? 0) + 1) renewed = true;
            if ((s.usedPercent ?? 0) > peak) peak = s.usedPercent ?? 0;
          }
        }
        if (!renewed) {
          savedLeft = Math.max(0, rawSavedLeft - (rawExp.keep ?? 0));
          if (expResetMs > now) savedResetMs = expResetMs;
        }
      }
    }
    const savedHours = Number.isFinite(savedResetMs) ? Math.max(1 / 60, (savedResetMs - now) / HOUR) : Math.max(1 / 60, hours);
    const savedAllowed = (savedLeft * REVIEW_RESERVE_FACTOR) / savedHours;
    savedOverPace = savedLeft <= 0 || savedRate2h > savedAllowed;
  }
  const paceCheckRate2h = Math.max(computePaceCheckRate2h(samples), savedRate2h);
  const currentSamples = samples.filter((s) => sameReset(s.resetsAt, a.resetsAt) && s.usedPercent != null);
  let baseSample: (typeof currentSamples)[number] | undefined;
  let lastSample: (typeof currentSamples)[number] | undefined;
  for (const s of currentSamples) {
    const t = Date.parse(s.at);
    if (t > now) continue;
    lastSample = s;
    if (t <= winStart) baseSample = s;
  }
  if (!baseSample && currentSamples.length) {
    baseSample = currentSamples.find((s) => Date.parse(s.at) >= winStart && Date.parse(s.at) <= now);
  }
  if (baseSample && lastSample && lastSample !== baseSample) {
    const delta = (lastSample.usedPercent ?? 0) - (baseSample.usedPercent ?? 0);
    if (delta > 0) {
      const spanHours = Math.min(2, Math.max((Date.parse(lastSample.at) - Math.max(Date.parse(baseSample.at), winStart)) / HOUR, 0.25));
      historyRate2h = delta / spanHours;
    }
  }
  let reviewHold = 0;
  function reviewBudget(cost: number) {
    const weekly = remaining - pendingCost(hours, true) - reviewHold;
    const session = short ? shortRoom - pendingCost(sessionHours, true) - reviewHold : Infinity;
    const margin = Math.min(weekly / hours, short ? session / sessionHours : Infinity) - standing;
    const spare = Math.min(weekly - standing * hours, short ? session - standing * sessionHours : Infinity) - cost;
    return { standing, margin, spare };
  }
  function room(cost: number) {
    const recent = recentRate();
    if (!(hours > 0 && sessionHours > 0 && rate > recent && cost > 0)) return -Infinity;
    const weekly = remaining - recent * hours - pendingCost();
    const session = short ? shortRoom - recent * sessionHours - pendingCost(sessionHours) : Infinity;
    return Math.min(weekly, session) - cost - reviewHold;
  }
  return {
    key: account(a),
    usable: remaining > 0 && hours > 0 && sessionHours > 0 && shortRoom > 0,
    resetsAt: a.resetsAt,
    expires: Math.min(reset, sessionEnd),
    reflectedAt,
    renewedAt,
    turns,
    at,
    rate,
    // Align with pace-check's 2-hour short window and 3-day reflected-interval ratio.
    measuredRate: Math.max(a.perHour ?? a.range?.perHour ?? 0, (turns.reduce((sum, t) => sum + overlap(t, now - 2 * HOUR, now), 0) * price) / 2, historyRate2h, paceCheckRate2h),
    savedOverPace,
    get recent() {
      return recentRate();
    },
    price,
    get pending() {
      return pendingCost();
    },
    now,
    jobs,
    turnPoints,
    estimates,
    room,
    reviewBudget,
    setReviewHold(points: number) { reviewHold = points; },
    get reviewHold() { return reviewHold; },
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
    if (!count && kind === "player") {
      // With no players in the retained history, reserve a full local lead.
      for (const a of accounts) if (a.estimates.lead) a.estimates.player = { ...a.estimates.lead, count: 0 };
      continue;
    }
    // Mean active time of 91 complete leads in the Dec 23–26 replay.
    const ms = count ? samples.reduce((n, q) => n + q.ms * q.count, 0) / count : 62 * 60_000;
    for (const a of accounts) {
      if (!a.estimates[kind] && a.price > 0) a.estimates[kind] = { ms, cost: ms * a.price, count: 0 };
    }
  }
}

export function nextSlot(a: Forecast, cost: number, start: number, resetsAt?: string | null) {
  const boundary = a.resetsAt ? Date.parse(a.resetsAt) - 168 * HOUR : NaN;
  if (start < a.renewedAt || (resetsAt && a.resetsAt && !sameReset(resetsAt, a.resetsAt) && start < boundary)) return a.renewedAt;
  return a.rate > a.recent ? start + (HOUR * cost) / (a.rate - a.recent) : Infinity;
}

export function choose(accounts: Forecast[], kind: Kind, plans?: Map<Forecast, ReturnType<typeof reviewPlan> | undefined>) {
  return accounts
    .flatMap((a) => {
      const quote = a.estimates[kind];
      if (!quote) return [];
      const plan = plans?.get(a);
      if (plan === null) return [];
      const spare = Math.min(a.room(quote.cost), a.reviewBudget(quote.cost).spare, plan?.spare ?? Infinity);
      return spare >= 0 ? [{ key: a.key, quote, spare }] : [];
    })
    .sort((a, b) => b.spare - a.spare)[0];
}

// Reprice the last commitment at each reading. A new week clears the
// spacing debt, while the live turn still counts against both balances.
export type Commitment = {
  id?: string;
  key: string;
  at: string;
  cost: number;
  resetsAt?: string | null;
  reported?: boolean;
  totals?: Record<string, { through: number; points: number; partial: boolean }>;
};
export function availableAccounts(accounts: Forecast[], commitments: Commitment[]) {
  const latest = new Map<string, Commitment>();
  for (const c of commitments) if ((latest.get(c.key)?.at ?? "") < c.at) latest.set(c.key, c);
  return accounts.filter((a) => {
    const c = latest.get(a.key);
    if (!c) return true;
    const at = Date.parse(c.at);
    const started = (c.id && a.jobs.get(c.id)?.first) || at;
    const paid = c.totals?.[a.key];
    const cost = c.reported && paid && !paid.partial && paid.points > 0 ? paid.points : c.cost;
    return at < a.at && nextSlot(a, cost, started, c.resetsAt) <= a.now;
  });
}

// Assign a start to its first account and a switch to its receiving account.
// Compare the same roles and report the actual coverage of each period.
export function comparison(accounts: Pick<Forecast, "key" | "turns">[], since: number, first: number, now: number) {
  const week = 7 * 24 * HOUR;
  const result = [
    { from: Math.max(first, since - week), to: since, starts: 0, moves: 0 },
    { from: Math.max(first, since), to: Math.min(now, since + week), starts: 0, moves: 0 },
  ];
  const last = new Map<string, string>();
  const turns = accounts.flatMap((a) => a.turns.filter((t) => t.kind !== "other").map((t) => ({ t, key: a.key }))).sort((a, b) => a.t.start - b.t.start);
  for (const { t, key } of turns) {
    const previous = last.get(t.id) ?? t.previousPool;
    last.set(t.id, key);
    const at = previous ? t.start : (t.created ?? t.start);
    const period = result.find((p) => at >= p.from && at < p.to);
    if (!period) continue;
    if (!previous) period.starts++;
    else if (previous !== key) period.moves++;
  }
  return result;
}

// Average weekly points per merged change, including repairs, from the
// 62 changes with complete prices in the day ending Dec 27 at 02:39 UTC.
export const reviewCost: Record<string, number> = { claudeAgent: 0.15, codex: 0.18, antigravity: 0.15 };
export const REVIEW_RESERVE_FACTOR = 0.90;
export type ReviewRule = "any-two" | "three";
type ReviewOptions = { changesPerHour?: number; leadCost?: number; prior?: string[] };

export function reviewBudgets(meters: Forecast[], writer: string, options: ReviewOptions = {}) {
  const { leadCost } = options;
  // Prefer Codex for its findings. Keep Claude available for standing work.
  return ["codex", "antigravity", "claudeAgent"].flatMap(key => {
    const cost = reviewCost[key]!;
    const meter = meters.find(m => m.key === key && m.usable);
    if (!meter) return [];
    const charge = cost + (writer === key ? leadCost ?? 0 : 0);
    const budget = meter.reviewBudget(charge);
    const demand = (options.changesPerHour ?? 0) * cost;
    const recent = meter.measuredRate;
    const required = Math.max(recent, budget.standing + demand);
    // Align sustainability with pace-check's 10% review reserve and saved-history state so an account the hook would hold is skipped when another allowed pair fits.
    return [{ key, cost, ...budget, recent, demand, required, fits: budget.spare >= 0, sustainable: !meter.savedOverPace && (budget.margin + budget.standing) * REVIEW_RESERVE_FACTOR >= required }];
  });
}

export function reviewPlan(meters: Forecast[], rule: ReviewRule, writer: string, options: ReviewOptions = {}) {
  const prior = options.prior ?? [];
  const budgets = reviewBudgets(meters, writer, options);
  const ranked = budgets.filter(b => b.fits);
  const minimum = rule === "three" ? 3 : 2;
  const sustainable = ranked.filter(b => b.sustainable);
  // Refuse unsustainable families whenever another allowed pair (or required set) fits (AGENT-737).
  const pool = sustainable.length >= minimum ? sustainable : ranked;
  const accounts = [...new Set(prior.filter(key => pool.some(b => b.key === key)))];
  for (const b of pool) {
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
