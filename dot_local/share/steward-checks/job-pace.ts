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
  priorMs?: number;
  history?: number | null;
  review?: { target: string; revision: string; seat: string };
  movable?: boolean;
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
  const rate = Math.min(a.mayUsePerHour ?? 0, remaining / hours);
  const samples = history
    .filter((h) => h.account === a.key && h.usedPercent != null && Date.parse(h.at) <= at)
    .sort((x, y) => Date.parse(x.at) - Date.parse(y.at));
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
  function complete(kind: Kind) {
    return entries.filter(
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
  }
  function estimate(kind: Kind) {
    const done = complete(kind);
    if (!done.length || !price) return null;
    const ms = done.reduce((sum, j) => sum + j.ms, 0) / done.length;
    const cost = done.reduce((sum, j) => sum + j.points, 0) / done.length || ms * price;
    return { ms, cost, count: done.length };
  }
  const estimates = { lead: estimate("lead"), player: estimate("player") };
  // Charge unobserved work even if it finished or crossed a reset. The recent
  // rate already includes measured turns, so never charge their full cost twice.
  const unmetered = turns.reduce((sum, t) => sum + overlap(t, reflectedAt, now) * price, 0);
  function pendingCost(horizon = hours) {
    let pending = unmetered;
    for (const { turn, ms, first } of entries) {
      if (turn.finished || turn.kind === "other" || turn.movedAway) continue;
      const estimate = estimates[turn.kind];
      if (!estimate) {
        pending = Infinity;
        break;
      }
      const elapsed = ms + (turn.priorMs ?? 0);
      if (turn.end == null) {
        // An active turn beyond the mean already contributes to recentRate.
        pending += estimate.cost * Math.max(0, 1 - elapsed / estimate.ms);
        continue;
      }
      // A pause can precede many more turns, even beyond the longest
      // completed job. Project the observed fraction of time active until
      // this window renews, up to a full job at this account's price.
      const fraction = ms / Math.max(now - first, ms, 1);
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
  const sessionHours = short ? (Date.parse(a.sessionResetsAt!) - now) / HOUR : Infinity;
  // Before the first pair use measured weekly points per session point.
  // Google Claude: Dec 26 meter change. Gemini: sum of the paired changes
  // from the earlier allowance log. Replace each with its own live ratio.
  // Without a measured conversion, budget one five-hour share of a week.
  const initial = a.driver !== "antigravity" ? 5 / 168 : a.scope === "Claude and GPT" ? 47.22 / 94.45 : 18 / 78.32;
  const shortRoom = short ? a.sessionLeft! * (weekPoints ? weekPoints / sessionPoints : initial) : Infinity;
  function room(cost: number) {
    const recent = recentRate();
    if (!(hours > 0 && sessionHours > 0 && rate > recent && cost > 0)) return -Infinity;
    const weekly = remaining - recent * hours - pendingCost();
    const session = short ? shortRoom - recent * sessionHours - pendingCost(sessionHours) : Infinity;
    return Math.min(weekly, session) - cost;
  }
  return {
    key: account(a),
    resetsAt: a.resetsAt,
    expires: Math.min(reset, short ? Date.parse(a.sessionResetsAt!) : Infinity),
    reflectedAt,
    renewedAt,
    turns,
    at,
    rate,
    complete,
    // At exhaustion use the plan's full weekly pace to value one point.
    moveRate: (short ? Math.min(rate, shortRoom / sessionHours) : rate) || 100 / 168,
    get overloaded() {
      return hours > 0 && sessionHours > 0 &&
        (remaining <= 0 || recentRate() > rate || remaining < recentRate() * hours + pendingCost() ||
         (short && shortRoom < recentRate() * sessionHours + pendingCost(sessionHours)));
    },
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

export function choose(accounts: Forecast[], kind: Kind) {
  return accounts
    .flatMap((a) => {
      const quote = a.estimates[kind];
      if (!quote) return [];
      const spare = a.room(quote.cost);
      return spare >= 0 ? [{ key: a.key, quote, spare }] : [];
    })
    .sort((a, b) => b.spare - a.spare)[0];
}

// Reprice the last commitment at each reading. A new week clears the
// spacing debt, while the live turn still counts against both balances.
export type Commitment = { id?: string; key: string; at: string; cost: number; resetsAt?: string | null };
export function availableAccounts(accounts: Forecast[], commitments: Commitment[]) {
  const latest = new Map<string, Commitment>();
  for (const c of commitments) if ((latest.get(c.key)?.at ?? "") < c.at) latest.set(c.key, c);
  return accounts.filter((a) => {
    const c = latest.get(a.key);
    if (!c) return true;
    const at = Date.parse(c.at);
    const started = (c.id && a.jobs.get(c.id)?.first) || at;
    return at < a.at && nextSlot(a, c.cost, started, c.resetsAt) <= a.now;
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

// Compare hours of allowance, since a point on one plan is not a point on another.
export function nextMove(accounts: Forecast[], destinations = accounts) {
  return accounts
    .flatMap((source) => {
      const typical = source.estimates.lead;
      if (!typical || !source.overloaded || source.moveRate <= 0) return [];
      return [...source.jobs.values()].flatMap(({ turn, ms }) => {
        if (!turn.movable || turn.movedAway || turn.kind !== "lead" || turn.finished || !turn.end || !turn.history) return [];
        // Move only leads with more estimated work ahead than behind.
        // A background wake-up changes neither side of that comparison.
        const elapsed = ms + (turn.priorMs ?? 0);
        if (typical.ms - elapsed <= elapsed) return [];
        const fraction = 1 - elapsed / typical.ms;
        // Discount parked work by the observed share of time active.
        const idle = Math.max(0, source.now - turn.end);
        const saved = fraction * typical.cost * (ms / (ms + idle));
        return destinations.flatMap((dest) => {
          const quote = dest.estimates.lead;
          if (dest === source || !quote || dest.rate <= 0) return [];
          const histories = dest.complete("lead").filter(j => j.turn.history && j.points > 0);
          const tokens = histories.reduce((n, j) => n + j.turn.history!, 0);
          if (!tokens) return [];
          // Estimate a whole history from complete jobs. Splitting one
          // job into many wake-ups does not shrink its context.
          const reload = turn.history * histories.reduce((n, j) => n + j.points, 0) / tokens;
          const remaining = fraction * quote.cost;
          if (remaining <= reload) return [];
          const cost = remaining + reload;
          const gain = saved / source.moveRate - reload / dest.moveRate;
          if (!(gain > 0 && dest.room(cost) >= 0)) return [];
          return [{ id: turn.id, from: source.key, to: dest.key, history: turn.history, saved, reload, cost, gain, sourceRate: source.moveRate, destinationRate: dest.moveRate }];
        });
      });
    })
    .sort((a, b) => b.gain - a.gain)[0];
}

export type Move = NonNullable<ReturnType<typeof nextMove>> & { at: string };

export function measuredTurn(move: Move, src: Forecast, dest: Forecast) {
  const turns = dest.turns.filter((t) => t.id === move.id && t.start >= Date.parse(move.at));
  if (!turns.length || turns.some((t) => !t.end || Math.min(src.at, dest.at) <= t.end!)) return;
  return turns.reduce((n, t) => n + t.end! - t.start, 0);
}

export function assessHandoff(move: Move, src: Forecast, dest: Forecast, ms: number, uncached: number | undefined, repeated: number, reviewHours = 0) {
  // A completed turn releases the next move. Only settlement gives us the whole cost.
  const job = dest.jobs.get(move.id);
  if (uncached != null && (!job?.turn.finished || !job.turn.end || dest.reflectedAt < job.turn.end)) return;
  const saved = ms * (1 - repeated) * src.price;
  const observed = job?.charges.filter(c => c.at > Date.parse(move.at)).reduce((n, c) => n + c.points, 0) ?? 0;
  // A renewal can hide the closing charge. Keep the known charges and
  // estimate at least the normal cost of the receiving time in that case.
  const partial = !!job?.partial;
  const spent = partial ? Math.max(observed, ms * dest.price) : observed;
  const reloaded = uncached == null ? null : Math.min(uncached, move.history);
  const loss = reloaded === null ? null : (move.reload * reloaded) / move.history + repeated * spent + reviewHours * move.destinationRate;
  let stopped: string | undefined;
  if (loss === null || !Number.isFinite(loss) || !spent || !src.price) stopped = "Moves stopped: missing cache or usage reading for the last handoff";
  else if (!saved || loss / move.destinationRate >= saved / move.sourceRate) stopped = "Moves stopped: reloading history and repeating work cost at least the estimated relief";
  return { saved, spent, observed, partial, reloaded, loss, stopped };
}
