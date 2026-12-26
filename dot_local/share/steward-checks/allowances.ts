// The weekly and monthly allowances T3 shows, and which of them need a warning. Pure: no I/O, no clock. allowance-check.ts gives it the readings, the kept history and what was already told.
//
// - A reading counts while it is at most 2 hours old, its reset has not passed, and (past 10 minutes) it is not older than a reading already recorded. For Claude and Codex, T3 copies older than 10 minutes ask the account hub first, falling back to T3 if the hub does not answer. A repeated `checkedAt` is never stored again or counted as a new point for the pace, while keeping the latest reading visible with its age. Five-hour allowances are left out: they come back by themselves.
// - The pace has a good range around the even pace, which uses up what is left just at the reset. Above it the allowance would run out first ("too fast"); below it a good part would be left over ("too slow"). `rangeOf` judges it.
// - The Coordinator gets one message when the pace leaves the range and one when it is back. For the week of a whole account, Main gets one only when it stayed outside for two windows, at least two hours, after the Coordinator was told.
// - An allowance is "low" when it is too fast, or has less than 10% left with more than a day to go. It is "used up" at 0%. Less than 10% and used up give one message each to both until the reset. A reset can come early (a free one was used): then the used share falls. That starts a new period, with no pace across the fall and no memory of the old message.
import { createHash } from "node:crypto";
import { burnRate, sameReset } from "./burn-rate.ts";
import type { HistoryLine } from "./burn-rate.ts";
import type { AccountLimits } from "./limits-hub.ts";

const HOUR_MS = 3_600_000;
const MAX_AGE_MS = 2 * HOUR_MS;
/** Past this age, ask the account hub for Claude and Codex and do not count a repeated `checkedAt` as a new reading. */
const HUB_REFRESH_AGE_MS = 10 * 60_000;
const LOW_PERCENT = 10;
/** A fall in the used share larger than this is a reset. A smaller one is rounding or jitter. */
const RESET_FALL = 1;
/** Recent pace: newest same-reset reading >= 1.5h old (within 6h), falling back to oldest >= 1h old right after a reset. */
const PACE = { lookBackHours: 6, recentTargetHours: 1.5, leastHistoryHours: 1, resetFall: RESET_FALL };

const PROVIDERS: Record<string, string> = { claudeAgent: "Claude", codex: "Codex", cursor: "Cursor", antigravity: "Antigravity" };
/** The providers our own account hub can read too, by the hub's name. */
const HUB_DRIVERS: Record<string, string> = { claude: "claudeAgent", codex: "codex" };

export interface Allowance {
  /** Names the allowance in the history and the marks. A hash, so neither holds an account name. */
  key: string;
  driver: string;
  /** Which account it is of, for telling apart only. Never shown, logged or kept. */
  account: string;
  provider: string;
  plan: string;
  kind: "weekly" | "monthly";
  /** What it is for when it is not the whole account ("Fable"); else empty. */
  scope: string;
  usedPercent: number;
  resetsAt: string | null;
  /** Five-hour session share left for the same account (overall weekly only); never triggers warnings. */
  sessionLeft?: number | null;
  sessionResetsAt?: string | null;
  /** When it was read, in ms. */
  at: number;
  source: "t3" | "hub";
}
export type NoticeRole = "main" | "coordinator";
/** Warnings of what is left, within one reset period. */
export type WarningStage = "below-10" | "used up";
const STAGE_RANK: Record<WarningStage, number> = { "below-10": 1, "used up": 2 };
/** One warning that was sent (or still pending for some roles after a partial send). `usedPercent` follows the readings, so a fall shows. */
export interface Mark {
  stage: WarningStage;
  resetsAt: string;
  usedPercent: number;
  /** Roles still waiting for this notice after a failed send; omitted once every target received it. */
  pending?: NoticeRole[];
  pendingText?: string;
  pendingName?: string;
}
export type Side = "in" | "too fast" | "too slow";
/** What was last told about the pace of one allowance; its key is the allowance's with `:pace` behind it. */
export interface PaceMark {
  side: Side;
  resetsAt: string;
  usedPercent: number;
  /** When this side was told, in ms. */
  since: number;
  /** Since when the pace itself is outside, before whole points could prove it; for measuring how fast a message comes. */
  outSince?: number;
  /** When the pace last came back into its range: the long look starts there, so the time before a shift is not told again. */
  back?: number;
  /** Main was told too. */
  main?: true;
  pending?: NoticeRole[];
}
export type Marks = Record<string, Mark | PaceMark>;
/** A reset expected before the one the account shows, and the percent to keep until then; by driver, for its whole-account week. */
export type Expected = Record<string, { resetsAt: string; keep: number }>;

/** One allowance as the log shows it. */
export interface Judged {
  name: string;
  /** Hashed account-window key (never an email); present on known allowances. */
  key?: string;
  driver?: string;
  kind?: "weekly" | "monthly";
  scope?: string;
  state: "ok" | "low" | "used up" | "not known";
  why?: string;
  left?: number;
  /** Points used per day at the recent pace; null while there are too few readings. */
  perDay?: number | null;
  /** Points used per hour at the recent pace; null while there are too few readings. */
  perHour?: number | null;
  /** Allowed points per hour to reach the reset (`left / hoursToReset`); null when no reset is known. */
  mayUsePerHour?: number | null;
  /** `mayUsePerHour - perHour` (positive = room to spare, negative = over budget); null when either is unknown. */
  headroomPerHour?: number | null;
  /** Hours spanned by the two readings behind `perHour`; null when `perHour` is null. */
  basisHours?: number | null;
  /** Five-hour session share left for the same account (overall weekly only); null when absent. */
  sessionLeft?: number | null;
  sessionResetsAt?: string | null;
  /** The pace against its good range, over the window that whole points need (`rangeOf`). */
  range?: { side: Side; perHour: number | null; hours: number | null; mayUsePerHour: number };
  /** The expected earlier reset that `range` counts to. */
  expected?: { resetsAt: string; keep: number };
  runsOutAt?: string | null;
  resetsAt?: string | null;
  readingAt?: string;
  ageMinutes?: number;
  source?: "t3" | "hub";
}
/** One change of side that was judged, for the log. `minutes`: from leaving the range to this message, or for "in" how long it was outside. */
export interface PaceChange { name: string; from: Side; to: Side; minutes: number; /** Sent again: the earlier row was not sent. */ retry?: true; /** Back before anybody heard that it was outside. */ heard?: false; /** Its reset ended it. */ reset?: true }
/** What was left when a period ended. */
export interface Ended { name: string; left: number; readingAt: string; resetsAt: string | null }
export interface Notice { key: string; mark: Mark | PaceMark; name: string; text: string; targets?: NoticeRole[] }

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const textOf = (v: unknown): string => (typeof v === "string" ? v.trim() : "");
const hash = (...parts: string[]): string => createHash("sha256").update(parts.join("\n")).digest("hex").slice(0, 16);
const scopeOf = (label: string): string => (/^overall$/i.test(label) ? "" : label.replace(/\b(weekly|monthly)\b/i, "").replace(/^\s*·\s*/, "").trim());
const timeOf = (v: unknown): string | null => (typeof v === "string" && !Number.isNaN(Date.parse(v)) ? new Date(v).toISOString() : null);

/** What `t3 usage limits` printed, or undefined when it is not that. An account whose limits T3 could not read is in `unread`. */
export function fromT3(text: string): { allowances: Allowance[]; unread: { driver: string; provider: string }[] } | undefined {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return undefined;
  }
  if (!isObject(parsed) || !Array.isArray(parsed.accounts)) return undefined;
  const allowances: Allowance[] = [];
  const unread: { driver: string; provider: string }[] = [];
  const ids: string[] = [];
  for (const account of parsed.accounts.filter(isObject)) {
    const driver = textOf(account.driver);
    const provider = PROVIDERS[driver] ?? (textOf(account.displayName) || driver);
    const limits = isObject(account.limits) ? account.limits : {};
    const at = Date.parse(textOf(limits.checkedAt));
    const windows = Array.isArray(limits.windows) ? limits.windows.filter(isObject) : [];
    if (windows.length === 0 || Number.isNaN(at)) {
      unread.push({ driver, provider });
      continue;
    }
    const id = textOf(account.id);
    const owner = textOf(account.email).toLowerCase() || id;
    const sessionWin = windows.find((w) => w.kind === "session" && /^session$/i.test(textOf(w.label)) && typeof w.usedPercent === "number" && Number.isFinite(w.usedPercent));
    const sessionLeft = sessionWin ? Math.max(0, Number((100 - (sessionWin.usedPercent as number)).toFixed(2))) : null;
    const sessionResetsAt = sessionWin ? timeOf(sessionWin.resetsAt) : null;
    for (const w of windows) {
      if ((w.kind !== "weekly" && w.kind !== "monthly") || typeof w.usedPercent !== "number" || !Number.isFinite(w.usedPercent)) continue;
      const scope = scopeOf(textOf(w.label));
      const session = w.kind === "weekly" && scope === "" ? { sessionLeft, sessionResetsAt } : {};
      allowances.push({ key: hash(driver, owner, w.kind, scope), driver, account: owner, provider, plan: textOf(account.plan).replace(/ (subscription|account)$/i, ""), kind: w.kind, scope, usedPercent: w.usedPercent, resetsAt: timeOf(w.resetsAt), ...session, at, source: "t3" });
      ids.push(id);
    }
  }
  // Two entries that would share a key are two accounts under one address: T3's own id keeps their history and marks apart.
  const shared = repeated(allowances);
  return { allowances: allowances.map((a, i) => (shared.has(a.key) ? { ...a, key: hash(a.key, ids[i]!), account: ids[i]! } : a)), unread };
}

/** The hub's reply as allowances. Two that cannot be told apart are left out: neither may get the other's history. */
export function fromHub(accounts: readonly AccountLimits[], at: number): Allowance[] {
  const found = accounts.flatMap((a) => {
    const sessionWin = a.windows.find((w) => /^session$/i.test(w.label));
    const sessionLeft = sessionWin ? Math.max(0, Number((100 - sessionWin.usedPercent).toFixed(2))) : null;
    const sessionResetsAt = sessionWin ? sessionWin.resetsAt : null;
    return a.windows.flatMap((w): Allowance[] => {
      const kind = /^weekly/i.test(w.label) ? "weekly" : w.label === "Monthly" ? "monthly" : undefined;
      if (kind === undefined) return [];
      const driver = HUB_DRIVERS[a.provider]!;
      const scope = scopeOf(w.label);
      const owner = a.name.toLowerCase();
      const session = kind === "weekly" && scope === "" ? { sessionLeft, sessionResetsAt } : {};
      return [{ key: hash(driver, owner, kind, scope), driver, account: owner, provider: PROVIDERS[driver]!, plan: "", kind, scope, usedPercent: w.usedPercent, resetsAt: w.resetsAt, ...session, at, source: "hub" }];
    });
  });
  const shared = repeated(found);
  return found.filter((a) => !shared.has(a.key));
}

/**
 * Two looks at the pace. `points`: what the allowed pace uses in the window; `slow` and `fast`: the range as factors of the allowed pace; `most`: the most hours of the window.
 * The short one shows a jump soon. The long one shows a small, steady miss that whole points hide from the short one, such as a third of Claude's week left over.
 * Chosen by a replay of 23 to 26 December 2026 (docs/allowance-warning.md).
 */
const LOOKS = { short: { points: 4, slow: 0.67, fast: 1.4, most: 12 }, long: { points: 12, slow: 0.8, fast: 1.15, most: 24 } };
const LEAST_WINDOW_HOURS = 0.75;
/** A jump: this many points within about half an hour, however short the history is. Not when the long look still shows too little use with the jump in it: then nothing is lost by it. Rounding is at most one of them. */
const JUMP = { points: 4, hours: 0.6 };
/** Not "too slow" while less than this would be left over at the reset. */
const LEAST_LEFT_OVER = 10;
const ESCALATE_MS = 2 * HOUR_MS;

export interface Range { side: Side; outside: boolean; perHour: number | null; hours: number | null; window: number; mayUse: number }

/**
 * On which side of its range the pace is. The readings are whole points, so a change of N points can be anything from N-1 to N+1: outside counts only when that whole span is outside.
 * A window is therefore as long as the allowed pace takes for some points. A heavy burst still shows at once, because its points add up within the window.
 */
function rangeOf({ a, history, end, keep, was, back }: { a: Allowance; history: readonly HistoryLine[]; end: number; keep: number; was: Side; back?: number }): Range {
  // A week starts at nothing used, seven days before its reset: so the first hours are not blind.
  if (a.kind === "weekly") history = [...history, { at: new Date(Date.parse(a.resetsAt!) - 7 * 24 * HOUR_MS).toISOString(), account: a.key, usedPercent: 0, resetsAt: a.resetsAt }];
  const pace = (hours: Pick<Parameters<typeof burnRate>[0], "lookBackHours" | "recentTargetHours" | "leastHistoryHours">, from = history) =>
    burnRate({ now: new Date(a.at), accounts: [a.key], readings: [{ name: a.key, usedPercent: a.usedPercent, resetsAt: a.resetsAt }], history: from, ...hours, resetFall: RESET_FALL }).accounts[0]!.basis;
  const hoursToEnd = (end - a.at) / HOUR_MS;
  const rest = Math.max(0, 100 - keep - a.usedPercent);
  const mayUse = rest / hoursToEnd;
  const windowOf = ({ points, most }: { points: number; most: number }): number => Math.min(most, Math.max(LEAST_WINDOW_HOURS, points / mayUse));
  const look = ({ points: want, slow, fast, most }: (typeof LOOKS)["short"], history: readonly HistoryLine[]) => {
    const window = windowOf({ points: want, most });
    const basis = pace({ lookBackHours: 36, recentTargetHours: window, leastHistoryHours: 0.5 }, history);
    if (basis === null) return undefined;
    const { points, hours } = basis;
    const perHour = points / hours;
    // Shorter than the short window it could be a pause.
    const maySlow = hours >= Math.min(window, windowOf(LOOKS.short)) && rest - perHour * hoursToEnd >= LEAST_LEFT_OVER;
    const inside = perHour <= mayUse * fast && !(maySlow && perHour < mayUse * slow);
    const side: Side = (points - 1) / hours > mayUse * fast ? "too fast" : maySlow && (points + 1) / hours < mayUse * slow ? "too slow" : "in";
    return { side, inside, perHour, hours, window };
  };
  const short = look(LOOKS.short, history);
  const long = look(LOOKS.long, back === undefined ? history : history.filter((h) => Date.parse(h.at) >= back));
  const jump = pace({ lookBackHours: JUMP.hours, leastHistoryHours: 0.05 });
  if (jump && jump.points >= JUMP.points && (jump.points - 1) / jump.hours > mayUse * LOOKS.short.fast && short?.side !== "too fast" && long?.side !== "too slow")
    return { side: "too fast", outside: true, perHour: jump.points / jump.hours, hours: jump.hours, window: short?.window ?? LEAST_WINDOW_HOURS, mayUse };
  if (!short) return { side: was, outside: false, perHour: null, hours: null, window: LEAST_WINDOW_HOURS, mayUse };
  const as = (from: typeof short, side: Side, outside: boolean): Range => ({ side, outside, perHour: from.perHour, hours: from.hours, window: from.window, mayUse });
  if (short.side !== "in") return as(short, short.side, true);
  // The long look still holds the hours before a shift: once the short pace is on the other side of the allowed one, the shift has worked.
  const shifted = (side: Side): boolean => (side === "too slow" ? short.perHour >= mayUse : side === "too fast" && short.perHour <= mayUse);
  const longSide: Side = long && long.perHour > mayUse ? "too fast" : "too slow";
  const longOutside = long !== undefined && !long.inside && !shifted(longSide);
  if (long && long.side !== "in" && longOutside) return as(long, long.side, true);
  if (was !== "in" && shifted(was)) return as(short, "in", false);
  const outside = !short.inside || longOutside;
  return as(long && longOutside && short.inside ? long : short, outside ? was : "in", outside);
}

function repeated(all: readonly Allowance[]): Set<string> {
  const seen = new Set<string>();
  return new Set(all.filter((a) => seen.has(a.key) || !seen.add(a.key)).map((a) => a.key));
}

/** Why a reading cannot be used now, or empty when it can. */
function outdated(a: Allowance, now: number, latestAt?: ReadonlyMap<string, number>): string {
  if (a.resetsAt !== null && Date.parse(a.resetsAt) <= now) return "it has reset since the reading";
  if (now - a.at > MAX_AGE_MS) return `the reading is ${((now - a.at) / HOUR_MS).toFixed(1)} hours old`;
  const last = latestAt?.get(a.key);
  if (last !== undefined && now - a.at > HUB_REFRESH_AGE_MS && a.at < last) {
    return `older than the last reading (${((now - a.at) / HOUR_MS).toFixed(1)} hours old)`;
  }
  return "";
}

const staleForHub = (a: Allowance, now: number): boolean => outdated(a, now) !== "" || now - a.at > HUB_REFRESH_AGE_MS;

type T3Reading = ReturnType<typeof fromT3>;

/** Whether the hub has to be asked: T3 gave nothing, or gave an unread or >10-minute-old Claude or Codex reading. */
export function needsHub(t3: T3Reading, now: number): boolean {
  const onHub = (x: { driver: string }): boolean => Object.values(HUB_DRIVERS).includes(x.driver);
  return t3 === undefined || t3.unread.some(onHub) || t3.allowances.some((a) => onHub(a) && staleForHub(a, now));
}

const day = (iso: string | number): string => {
  const at = new Date(iso);
  const date = at.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" }).replace(",", "");
  return `${date} at ${at.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}`;
};

const fmtRates = (usedRate: number, maxRate: number): [string, string] => {
  const [u1, m1] = [usedRate.toFixed(1), maxRate.toFixed(1)];
  return u1 !== m1 ? [u1, m1] : [usedRate.toFixed(2), maxRate.toFixed(2)];
};

/** The provider, with the plan when two accounts of it have the same kind of allowance. */
function ownerOf(a: Allowance, all: readonly Allowance[]): string {
  const twin = all.some((b) => b !== a && b.driver === a.driver && b.account !== a.account && b.kind === a.kind && b.scope === a.scope);
  if (!twin) return a.provider;
  return a.plan ? `${a.provider} (${a.plan})` : `one ${a.provider} account`;
}

/** The message about the pace: the pace, the allowed one, how much to shift, and what happens otherwise. */
function paceText({ name, range, end, early, left, a }: { name: string; range?: Range; end: number | null; early?: Expected[string]; left: number; a: Allowance }, mark: PaceMark): string {
  const { perHour, hours, mayUse } = range!;
  const [uses, may] = fmtRates(perHour ?? 0, mayUse);
  const span = hours === null ? "" : hours < 0.95 ? ` over the last ${Math.round(hours * 60)} minutes` : ` over the last ${hours.toFixed(1).replace(/\.0$/, "")} hours`;
  const rates = `${uses} points an hour${span}, may use ${may}`;
  const reset = early ? `the reset expected on ${day(end!)} (keeping ${early.keep}%)` : `it resets on ${day(end!)}`;
  if (mark.side === "in") return `${name} is ${(perHour ?? 0) < mayUse * LOOKS.short.slow ? "no longer outside its range, as little would be left over" : "back in its range"}: ${rates}. It has ${left}% left; ${reset}.`;
  const off = Math.abs((perHour ?? 0) - mayUse);
  const shift = off.toFixed(off < 1 ? 2 : 1);
  const still = mark.main ? "still " : "";
  if (mark.side === "too fast") {
    const out = perHour ? a.at + ((100 - a.usedPercent) / perHour) * HOUR_MS : end!;
    return `${name} is ${still}used too fast: ${rates}. Shift about ${shift} points an hour away from it. It has ${left}% left and runs out on ${day(out)} at this pace; ${reset}.`;
  }
  const over = Math.round(100 - a.usedPercent - (perHour ?? 0) * ((end! - a.at) / HOUR_MS));
  return `${name} is ${still}used too slowly: ${rates}. There is room for about ${shift} points an hour more. At this pace ${over}% is left over; ${reset}.`;
}

export interface JudgeInput {
  now: number;
  t3: T3Reading;
  /** The hub's allowances; undefined when it was not asked or could not be read. */
  hub?: readonly Allowance[];
  history: readonly HistoryLine[];
  marks: Marks;
  expected?: Expected;
  /** Make one message marked as a test, whatever the numbers say. */
  test?: boolean;
}
export interface JudgeResult { allowances: Judged[]; notices: Notice[]; marks: Marks; keep: HistoryLine[]; paceChanges: PaceChange[]; ended: Ended[] }

export function judge({ now, t3, hub = [], history, marks, expected = {}, test = false }: JudgeInput): JudgeResult {
  const seen = new Set(history.map((h) => `${h.account} ${Date.parse(h.at)}`));
  const latestAt = new Map<string, number>();
  for (const h of history) {
    const t = Date.parse(h.at);
    if (!Number.isNaN(t) && t > (latestAt.get(h.account) ?? -Infinity)) latestAt.set(h.account, t);
  }
  const repeatAt = test ? undefined : latestAt;
  const fromT3Now = t3?.allowances ?? [];
  const plans = new Map(fromT3Now.map((a) => [a.key, a.plan]));
  const freshHub = new Map(hub.filter((a) => outdated(a, now) === "").map((a) => [a.key, { ...a, plan: plans.get(a.key) ?? "" }]));
  const usable: Allowance[] = [];
  const have = new Set<string>();
  for (const a of fromT3Now) {
    const picked = staleForHub(a, now) && freshHub.has(a.key) ? freshHub.get(a.key)! : outdated(a, now, repeatAt) === "" ? a : undefined;
    if (picked) { usable.push(picked); have.add(picked.key); }
  }
  for (const [key, a] of freshHub) if (!have.has(key)) { usable.push(a); have.add(key); }
  const known = new Set(usable.map((a) => a.key));

  const judged = usable.map((a) => {
    const owner = ownerOf(a, usable);
    const thing = [a.kind, a.scope, "allowance"].filter(Boolean).join(" ");
    const burn = burnRate({ now: new Date(a.at), accounts: [a.key], readings: [{ name: a.key, usedPercent: a.usedPercent, resetsAt: a.resetsAt }], history, ...PACE }).accounts[0]!;
    const rest = Math.max(0, 100 - a.usedPercent);
    const left = rest === 0 ? 0 : Math.max(1, Math.round(rest)); // for the text: 0% only when nothing is left
    const resetMs = a.resetsAt === null ? null : Date.parse(a.resetsAt);
    const plan = a.kind === "weekly" && a.scope === "" ? expected[a.driver] : undefined;
    const early = plan !== undefined && resetMs !== null && Date.parse(plan.resetsAt) > now && Date.parse(plan.resetsAt) < resetMs ? plan : undefined;
    const end = early ? Date.parse(early.resetsAt) : resetMs;
    // What `lead-next` and the stewards pick work by: the account's own reset. The expected one only counts for the messages (`range`).
    const mayUse = resetMs !== null && resetMs > a.at ? rest / ((resetMs - a.at) / HOUR_MS) : null;
    const headroom = mayUse !== null && burn.rate !== null ? mayUse - burn.rate : null;
    const paceKey = `${a.key}:pace`;
    const saved = marks[paceKey];
    const told = saved && "side" in saved && a.resetsAt !== null && sameReset(a.resetsAt, saved.resetsAt) && a.usedPercent >= saved.usedPercent - RESET_FALL ? saved : undefined;
    const over = saved && "side" in saved && saved.side !== "in" && !told && a.resetsAt !== null ? saved : undefined; // it was outside when its period ended
    const paced = end !== null && end > a.at && rest > 0;
    const range = paced ? rangeOf({ a, history, end, keep: early?.keep ?? 0, was: told?.side ?? "in", back: told?.back }) : undefined;
    const belowTen = resetMs !== null && rest > 0 && rest < LOW_PERCENT && resetMs - now > 24 * HOUR_MS;
    // With no reset time there is no "until its reset", so there is nothing to say.
    const stage: WarningStage | undefined = a.resetsAt === null ? undefined : rest === 0 ? "used up" : belowTen ? "below-10" : undefined;
    const state: Judged["state"] = stage === "used up" ? "used up" : stage !== undefined || range?.side === "too fast" ? "low" : "ok";
    const log: Judged = {
      name: `${owner} ${thing}`, key: a.key, driver: a.driver, kind: a.kind, scope: a.scope, state, left,
      perDay: burn.rate === null ? null : Number((burn.rate * 24).toFixed(2)),
      perHour: burn.rate === null ? null : Number(burn.rate.toFixed(2)),
      mayUsePerHour: mayUse === null ? null : Number(mayUse.toFixed(2)),
      headroomPerHour: headroom === null ? null : Number(headroom.toFixed(2)),
      basisHours: burn.basis === null ? null : Number(burn.basis.hours.toFixed(2)),
      ...(a.kind === "weekly" && a.scope === "" ? { sessionLeft: a.sessionLeft ?? null, sessionResetsAt: a.sessionResetsAt ?? null } : {}),
      ...(range ? { range: { side: range.side, perHour: range.perHour === null ? null : Number(range.perHour.toFixed(2)), hours: range.hours === null ? null : Number(range.hours.toFixed(2)), mayUsePerHour: Number(range.mayUse.toFixed(2)) } } : {}),
      ...(early ? { expected: early } : {}),
      runsOutAt: burn.runOutAt, resetsAt: a.resetsAt, readingAt: new Date(a.at).toISOString(), ageMinutes: Math.round((now - a.at) / 60_000), source: a.source,
    };
    const name = `${owner}'s ${thing}`.replace(/^one /, "One ");
    const amount = `${name} has ${left}% left${a.resetsAt === null ? "" : ` and resets on ${day(a.resetsAt)}`}.`;
    const spanHours = burn.basis !== null ? Math.round(burn.basis.hours) : 0;
    const period = burn.basis !== null && burn.basis.hours < 18 ? (spanHours <= 1 ? "the last hour" : `the last ${spanHours} hours`) : "the last day";
    const [usesNow, mayNow] = fmtRates(burn.rate ?? 0, mayUse ?? 0);
    const text = rest === 0 ? `${name} is used up. It comes back on ${day(a.resetsAt ?? now)}.`
      : burn.shortByHours !== null ? `At the pace of ${period}, ${name.replace(/^One /, "one ")} runs out on ${day(burn.runOutAt!)}, before it resets on ${day(a.resetsAt!)}. It has ${left}% left; uses ${usesNow} points an hour, may use ${mayNow}.`
      : `${amount} ${burn.rate === null ? "How long it will last is not known yet." : `At the pace of ${period} it lasts until then.`}`;
    return { a, log, stage, text, amount, name, range, told, over, paceKey, end, early, left };
  });

  // A mark holds until the allowance's reset. A reading that is missing now changes nothing; a moved reset or a fall in use ends it.
  const kept: Record<string, Mark> = {};
  const keptPace: Record<string, PaceMark> = {};
  for (const [key, mark] of Object.entries(marks)) {
    if ("side" in mark) {
      if (!usable.some((u) => `${u.key}:pace` === key) && Date.parse(mark.resetsAt) > now - 24 * HOUR_MS) keptPace[key] = mark;
      continue;
    }
    if (!(mark.stage in STAGE_RANK)) continue; // a "pace" or "low" mark of the hourly check
    const a = usable.find((u) => u.key === key);
    if (a === undefined) {
      if (Date.parse(mark.resetsAt) > now) kept[key] = mark;
    } else if (a.resetsAt !== null && sameReset(a.resetsAt, mark.resetsAt) && a.usedPercent >= mark.usedPercent - RESET_FALL) {
      kept[key] = { ...mark, resetsAt: a.resetsAt, usedPercent: a.usedPercent };
    }
  }

  // Cursor shows one allowance under two names while they are equal: the plain one speaks for both, unless only one of them needs a warning.
  const equal = (x: Allowance, y: Allowance): boolean => x.driver === "cursor" && y.driver === "cursor" && x.account === y.account && x.kind === y.kind && x.usedPercent === y.usedPercent && x.resetsAt === y.resetsAt;
  type Row = (typeof judged)[number];
  const spokenFor = (x: Row, same: (y: Row) => boolean): boolean => judged.some((y) => y !== x && equal(x.a, y.a) && same(y) && (y.a.scope === "" ? x.a.scope !== "" : x.a.scope !== "" && y.a.scope < x.a.scope));
  const speaks = judged.filter((x) => !spokenFor(x, (y) => x.stage === y.stage));
  const speaksOfPace = judged.filter((x) => !spokenFor(x, (y) => x.range?.side === y.range?.side));
  const stageNotices = speaks
    .filter(({ a, stage }) => stage !== undefined && (kept[a.key] === undefined || STAGE_RANK[stage] > STAGE_RANK[kept[a.key]!.stage]))
    .map(({ a, log, stage, text }): Notice => ({ key: a.key, name: log.name, text, mark: { stage: stage!, resetsAt: a.resetsAt!, usedPercent: a.usedPercent } }));
  const freshKeys = new Set(stageNotices.map((n) => n.key));
  const retryNotices: Notice[] = [];
  for (const [key, mark] of Object.entries(kept)) {
    if (!mark.pending?.length || freshKeys.has(key)) continue;
    const current = judged.find(({ a, stage }) => a.key === key && (stage === mark.stage || (mark.stage === "below-10" && a.usedPercent > 100 - LOW_PERCENT && a.usedPercent < 100)));
    const text = current?.text ?? mark.pendingText;
    if (!text) continue;
    retryNotices.push({
      key,
      name: current?.log.name ?? mark.pendingName ?? key,
      text,
      mark: { stage: mark.stage, resetsAt: mark.resetsAt, usedPercent: mark.usedPercent },
      targets: mark.pending,
    });
  }

  const paceNotices: Notice[] = [];
  const paceChanges: PaceChange[] = [];
  for (const j of judged) {
    const { a, range, told, over, paceKey } = j;
    if (over) {
      // Its reset came: the last word was to shift, so say that this is over. Whoever never heard that word hears nothing.
      const heard = (["coordinator", ...(over.main ? ["main" as const] : [])] as NoticeRole[]).filter((role) => !over.pending?.includes(role));
      paceChanges.push({ name: j.log.name, from: over.side, to: "in", reset: true, minutes: Math.round((a.at - over.since) / 60_000) });
      const mark: PaceMark = { side: "in", since: a.at, resetsAt: a.resetsAt!, usedPercent: a.usedPercent };
      if (heard.length === 0) continue;
      paceNotices.push({ key: paceKey, name: j.log.name, mark, targets: heard, text: `${j.name} has reset: ${j.left}% left${range ? `, may use ${range.mayUse.toFixed(range.mayUse < 1 ? 2 : 1)} points an hour` : ""}. What was said about its pace is over.` });
      keptPace[paceKey] = { ...mark, pending: heard };
      continue;
    }
    // No pace to judge, or its twin speaks for it: what was told stays.
    if (!range || range.perHour === null || !speaksOfPace.includes(j)) {
      if (told) keptPace[paceKey] = told;
      continue;
    }
    const was = told?.side ?? "in";
    const { pending, ...before } = told ?? { side: "in" as const, since: a.at };
    const { outSince: _, ...rest } = before;
    // Straight from one side to the other: the new side is outside only since now.
    const flipped = was !== "in" && range.side !== "in" && range.side !== was;
    const mark: PaceMark = { ...rest, resetsAt: a.resetsAt!, usedPercent: a.usedPercent, ...(range.outside ? { outSince: (flipped ? undefined : before.outSince) ?? a.at } : {}) };
    // Nobody heard that it was outside, so nobody hears that it is back.
    const unheard = range.side === "in" && was !== "in" && pending?.includes("coordinator");
    let targets: NoticeRole[] | undefined;
    if (range.side !== was) {
      paceChanges.push({ name: j.log.name, from: was, to: range.side, ...(unheard ? { heard: false as const } : {}), minutes: Math.round((now - (range.side === "in" ? mark.since : mark.outSince ?? a.at)) / 60_000) });
      if (!unheard) targets = mark.main && !pending?.includes("main") ? ["coordinator", "main"] : ["coordinator"];
      mark.side = range.side;
      mark.since = now;
      if (range.side === "in") mark.back = a.at;
      else delete mark.back;
      if (range.side === "in" || pending?.includes("main")) delete mark.main;
    } else if (pending?.length) {
      targets = pending;
      if (pending.includes("coordinator")) {
        paceChanges.push({ name: j.log.name, from: was, to: was, retry: true, minutes: Math.round((now - (mark.outSince ?? mark.since)) / 60_000) });
        mark.since = now; // the time to shift starts when it was heard
      }
    }
    else if (was !== "in" && !mark.main && a.kind === "weekly" && a.scope === "" && now - mark.since >= Math.max(ESCALATE_MS, 2 * range.window * HOUR_MS)) {
      mark.main = true;
      targets = ["main"];
    }
    if (targets) paceNotices.push({ key: paceKey, name: j.log.name, mark, targets, text: paceText(j, mark) });
    if (targets) keptPace[paceKey] = { ...mark, pending: targets };
    else if (mark.side !== "in" || mark.outSince !== undefined || mark.back !== undefined) keptPace[paceKey] = mark;
  }
  const notices = [...stageNotices, ...retryNotices, ...paceNotices];

  const ended = usable.flatMap((a): Ended[] => {
    const last = history.filter((h) => h.account === a.key && typeof h.usedPercent === "number").reduce<HistoryLine | undefined>((x, h) => (x === undefined || Date.parse(h.at) > Date.parse(x.at) ? h : x), undefined);
    if (last === undefined || (sameReset(last.resetsAt, a.resetsAt) && a.usedPercent >= last.usedPercent! - RESET_FALL)) return [];
    return [{ name: judged.find((j) => j.a === a)!.log.name, left: Number((100 - last.usedPercent!).toFixed(1)), readingAt: last.at, resetsAt: last.resetsAt ?? null }];
  });


  const nullRates = { perDay: null, perHour: null, mayUsePerHour: null, headroomPerHour: null } as const;
  const unknown: Judged[] = [
    ...(t3 === undefined ? [{ name: "what only T3 shows", state: "not known" as const, why: "T3 could not be read", ...nullRates }] : []),
    ...fromT3Now.filter((a) => !known.has(a.key)).map((a): Judged => ({ name: `${ownerOf(a, fromT3Now)} ${[a.kind, a.scope, "allowance"].filter(Boolean).join(" ")}`, state: "not known", why: outdated(a, now, repeatAt), ...nullRates })),
    ...(t3?.unread ?? []).filter((u) => !hub.some((h) => h.driver === u.driver)).map((u): Judged => ({ name: u.provider, state: "not known", why: "T3 has no reading", ...nullRates })),
  ];
  const least = [...speaks].sort((x, y) => x.log.left! - y.log.left!)[0];
  const testNotice: Notice = { key: "", name: "test", mark: { stage: "below-10", resetsAt: "", usedPercent: 0 }, text: `TEST: nothing is wrong, this only shows that allowance warnings arrive here. ${least?.amount ?? "No allowance could be read just now."}` };
  return {
    allowances: [...judged.map((j) => j.log), ...unknown],
    notices: test ? [testNotice] : notices,
    marks: test ? marks : { ...kept, ...keptPace },
    paceChanges: test ? [] : paceChanges,
    ended: test ? [] : ended,
    keep: test ? [] : usable.map((a): HistoryLine => ({ at: new Date(a.at).toISOString(), account: a.key, usedPercent: a.usedPercent, resetsAt: a.resetsAt })).filter((h) => !seen.has(`${h.account} ${Date.parse(h.at)}`)),
  };
}
