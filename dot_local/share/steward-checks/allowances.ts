// The weekly and monthly allowances T3 shows, and which of them need a warning. Pure: no I/O, no clock. allowance-check.ts gives it the readings, the kept history and what was already told.
//
// - A reading counts while it is at most 2 hours old, its reset has not passed, and (past 10 minutes) it is not older than a reading already recorded. For Claude and Codex, T3 copies older than 10 minutes ask the account hub first, falling back to T3 if the hub does not answer. A repeated `checkedAt` is never stored again or counted as a new point for the pace, while keeping the latest reading visible with its age. Five-hour allowances are left out: they come back by themselves.
// - The pace has a good range around the even pace, which uses up what is left just at the reset. Above it the allowance would run out first ("too fast"); below it a good part would be left over ("too slow"). `rangeOf` judges it.
// - The Coordinator gets one message when the pace leaves the range and one when it is back. Main gets none about the pace.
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
  /** Five-hour session share left for the same account (matching weekly scope); never triggers warnings. */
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
  earlyClear?: boolean;
  side: Side;
  resetsAt: string;
  usedPercent: number;
  /** When this side was told, in ms. */
  since: number;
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
  /** Five-hour session share left for the same account (matching weekly scope); null when absent. */
  sessionLeft?: number | null;
  sessionResetsAt?: string | null;
  /** The pace against its good range, over the window that whole points need (`rangeOf`). */
  range?: { side: Side; perHour: number | null; hours: number | null; mayUsePerHour: number };
  /** The expected earlier reset that `range` counts to. */
  expected?: { resetsAt: string; keep: number };
  heldBack?: number;
  runsOutAt?: string | null;
  resetsAt?: string | null;
  readingAt?: string;
  ageMinutes?: number;
  source?: "t3" | "hub";
}
/** One change of side that was judged, for the log. `minutes`: from the start of the window that shows it to the message (at most so long it was outside unheard); for "in" since the message that it was outside; for a retry since the first try. */
export interface PaceChange { name: string; from: Side; to: Side; minutes: number; /** Sent again: the earlier row was not sent. */ retry?: true; /** Its reset ended it. */ reset?: true }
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
    for (const w of windows) {
      if ((w.kind !== "weekly" && w.kind !== "monthly") || typeof w.usedPercent !== "number" || !Number.isFinite(w.usedPercent)) continue;
      const scope = scopeOf(textOf(w.label));
      // Google has two independent pairs of windows on the same login.
      const short = windows.find((x) => x.kind === "session" && textOf(x.label).replace(/\bsession$/i, "").trim() === scope && Number.isFinite(x.usedPercent));
      const session = w.kind === "weekly" && (short || !scope)
        ? { sessionLeft: short ? Math.max(0, Number((100 - Number(short.usedPercent)).toFixed(2))) : null, sessionResetsAt: short ? timeOf(short.resetsAt) : null } : {};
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
 * The good range as factors of the allowed pace. `points`: what the allowed pace uses in the window; `most`: the most hours of the window. Chosen by a replay of 23 to 26 December 2026 (docs/allowance-warning.md).
 * "Too fast" is judged over the short window. "Too slow" only over the long one: in the short one a normal pause looks slow.
 */
const FAST = { points: 4, most: 12, factor: 1.4 };
const SLOW = { points: 12, most: 24, factor: 0.8 };
const LEAST_WINDOW_HOURS = 0.75;
/** A jump: this many points within about half an hour, however short the history is. Rounding is at most one of them. */
const JUMP = { points: 5, hours: 0.6 };
/** Not "too slow" while less than this would be left over at the reset. */
const LEAST_LEFT_OVER = 10;

const RECOVERY_HOURS = 2;

export interface Range { earlyClear?: boolean; side: Side; perHour: number | null; hours: number | null; mayUse: number }

/** The last two observed increases, ignoring flat readings. Large gaps cannot establish a burst. */
function lastSteps(a: Allowance, history: readonly HistoryLine[], since: number) {
  const readings = history.filter(h => h.account === a.key && h.usedPercent !== undefined &&
    Date.parse(h.at) < a.at && Date.parse(h.at) >= since).sort((x, y) => Date.parse(y.at) - Date.parse(x.at));
  let at = a.at;
  let used = a.usedPercent;
  let separate = false;
  let last: number | undefined;
  for (const h of readings) {
    const before = Date.parse(h.at);
    if (!sameReset(h.resetsAt, a.resetsAt) || at - before > JUMP.hours * HOUR_MS || h.usedPercent! > used) break;
    const increase = Math.floor(used) - Math.floor(h.usedPercent!);
    if (increase === 0 && used !== h.usedPercent && last === undefined) return {};
    if (last !== undefined && increase === 0) separate = true;
    if (increase > 0) {
      if (increase !== 1) return { burst: last === undefined && increase > 1 };
      if (last !== undefined) {
        if (!separate) return { burst: true };
        return a.at - at <= RECOVERY_HOURS * HOUR_MS ? { hours: (last - at) / HOUR_MS } : {};
      }
      last = at;
    }
    at = before;
    used = h.usedPercent!;
  }
  return {};
}

/**
 * On which side of its range the pace is. The readings are whole points, so a change of N points can be anything from N-1 to N+1: outside counts only when that whole span is outside.
 * A window is therefore as long as the allowed pace takes for some points. A heavy burst still shows at once, because its points add up within the window.
 */
function rangeOf({ a, history, end, keep, told }: { a: Allowance; history: readonly HistoryLine[]; end: number; keep: number; told?: PaceMark }): Range {
  const was = told?.side ?? "in";
  // A week starts at nothing used, seven days before its reset: so the first hours are not blind.
  if (a.kind === "weekly") history = [...history, { at: new Date(Date.parse(a.resetsAt!) - 7 * 24 * HOUR_MS).toISOString(), account: a.key, usedPercent: 0, resetsAt: a.resetsAt }];
  const pace = (hours: Pick<Parameters<typeof burnRate>[0], "lookBackHours" | "recentTargetHours" | "leastHistoryHours">) =>
    burnRate({ now: new Date(a.at), accounts: [a.key], readings: [{ name: a.key, usedPercent: a.usedPercent, resetsAt: a.resetsAt }], history, ...hours, resetFall: RESET_FALL }).accounts[0]!.basis;
  const hoursToEnd = (end - a.at) / HOUR_MS;
  const rest = Math.max(0, 100 - keep - a.usedPercent);
  const mayUse = rest / hoursToEnd;
  const over = ({ points, most }: { points: number; most: number }) => {
    const window = Math.min(most, Math.max(LEAST_WINDOW_HOURS, points / mayUse));
    const basis = pace({ lookBackHours: 36, recentTargetHours: window, leastHistoryHours: 0.5 });
    return basis && { points: basis.points, hours: basis.hours, perHour: basis.points / basis.hours, window };
  };
  const as = (side: Side, basis: { points: number; hours: number }): Range => ({ side, perHour: basis.points / basis.hours, hours: basis.hours, mayUse });
  const short = over(FAST);
  const window = short?.window ?? LEAST_WINDOW_HOURS;
  const long = over(SLOW);
  // Shorter than the short window it could be a pause.
  const tooSlow = long !== null && long.hours >= window && rest - long.perHour * hoursToEnd >= LEAST_LEFT_OVER && (long.points + 1) / long.hours < mayUse * SLOW.factor;
  const tooFast = (x: { points: number; hours: number }): boolean => (x.points - 1) / x.hours > mayUse * FAST.factor;
  if (short && tooFast(short)) return as("too fast", short);
  const jump = pace({ lookBackHours: JUMP.hours, leastHistoryHours: 0.05 });
  if (jump && jump.points >= JUMP.points && tooFast(jump)) return as("too fast", jump);
  if (!short) return { side: was, perHour: null, hours: null, mayUse };
  if (told?.side === "too slow") {
    const steps = lastSteps(a, history, told.since);
    if (steps.burst) return as("too slow", short);
    const hours = steps.hours;
    if (hours && hours <= RECOVERY_HOURS && 1 / hours >= mayUse * SLOW.factor && 1 / hours <= mayUse * FAST.factor) {
      return { ...as("in", { points: 1, hours }), earlyClear: true };
    }
  }
  if (was !== "too fast" && tooSlow) {
    if (told?.earlyClear && (a.at - short.hours * HOUR_MS < told.since || (short.points + 1) / short.hours >= mayUse * SLOW.factor)) {
      return as("in", short);
    }
    return as("too slow", long);
  }
  // Back only at the allowed pace itself (or, for "too slow", once the long window's projected leftover drops below half the entry threshold), not at the edge of the range, where whole points would send it to and fro.
  const isBack = was === "too fast" ? short.perHour <= mayUse : was === "too slow" ? short.perHour >= mayUse || (long !== null && rest - long.perHour * hoursToEnd < LEAST_LEFT_OVER / 2) : true;
  return as(isBack ? "in" : was, short);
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
  if (mark.side === "in") return `${name} is back in its range: ${rates}. It has ${left}% left; ${reset}.`;
  const off = Math.abs((perHour ?? 0) - mayUse);
  const shift = off.toFixed(off < 1 ? 2 : 1);
  if (mark.side === "too fast") {
    const out = perHour ? a.at + ((100 - a.usedPercent) / perHour) * HOUR_MS : end!;
    return `${name} is used too fast: ${rates}. Shift about ${shift} points an hour away from it. It has ${left}% left and runs out on ${day(out)} at this pace; ${reset}.`;
  }
  const over = Math.round(100 - a.usedPercent - (perHour ?? 0) * ((end! - a.at) / HOUR_MS));
  return `${name} is used too slowly: ${rates}. There is room for about ${shift} points an hour more. At this pace ${over}% is left over; ${reset}.`;
}

// Through the end of tomorrow in Pacific time, including the day clocks go back.
const TWO_PACIFIC_DAYS = 49 * HOUR_MS;
export type Announcement = { announcedAt: string; resetsAt: string };

export function validAnnouncement(a: Announcement | undefined, now: number): a is Announcement {
  const start = timestamp(a?.announcedAt);
  const end = timestamp(a?.resetsAt);
  return start <= now && end > start && end <= start + TWO_PACIFIC_DAYS;
}

function timestamp(value: unknown): number {
  if (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/.test(value)) return NaN;
  const ms = Date.parse(value);
  return Number.isFinite(ms) && new Date(ms).toISOString() === value ? ms : NaN;
}

const pacific = new Intl.DateTimeFormat("en-CA", {
  timeZone: "America/Los_Angeles", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

const pacificParts = (ms: number) => Object.fromEntries(pacific.formatToParts(ms).map(p => [p.type, Number(p.value)]));

// A delayed refill from today cannot fulfill tomorrow's reset. Midnight closes the preceding day.
export function refillSince(post: Announcement): number {
  const ms = Date.parse(post.resetsAt) - 1;
  const p = pacificParts(ms);
  const utc = Date.UTC(p.year!, p.month! - 1, p.day!);
  return Math.max(Date.parse(post.announcedAt), utc + (pacificParts(utc + 7 * HOUR_MS).hour === 0 ? 7 : 8) * HOUR_MS);
}

// Treat the post's calendar day as Pacific even when UTC is already a day ahead.
function deadline(text: string, posted: number): number {
  if (!/\breset\b/i.test(text) || /\?|\b(?:maybe|may|might|could|possibly|perhaps|rumou?red|unconfirmed|probably|hope to|not going to|cancelled|canceled|delayed|no reset|next week|day after tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b/i.test(text)) return NaN;
  if (/\b(?:UTC|GMT|[ECM][DS]?T|won['’]t|will not|not land|instead of|or \d+|on (?:\d+|[A-Za-z]+ \d+))\b/i.test(text)) return NaN;
  const times = [...text.matchAll(/\b\d+(?::\d+)?\s*[ap]m\b|\b(?:EOD|midnight)\b/gi)];
  const match = /\b(?:by|before|around|at|landing)\s+(?:(1[0-2]|[1-9])(?::([0-5]\d))?\s*([ap])m\s+P[DS]?T|EOD|midnight)\b/i.exec(text);
  const dayOnly = /^(?:@\w+\s+)*(?:(?:we(?:'ll| will)|global|another|codex)\s+)?reset(?: again)? tomorrow[.!]*$/i.test(text.trim()) ||
    /^tomorrow,? we (?:will )?reset(?: again)?[.!]*$/i.test(text.trim());
  if (!dayOnly && (times.length !== 1 || !match)) return NaN;
  const [, hour, minute, half] = match ?? [];
  const tomorrow = /\btomorrow\b/i.test(text);
  if (tomorrow && /\btoday\b/i.test(text)) return NaN;
  const day = pacificParts(posted);
  const h = hour ? Number(hour) % 12 + (half!.toLowerCase() === "p" ? 12 : 0) : 0;
  const m = Number(minute ?? 0);
  const local = Date.UTC(day.year!, day.month! - 1, day.day! + Number(tomorrow) + Number(!hour), h, m);
  const matches = [7, 8].map(offset => local + offset * HOUR_MS).filter(ms => {
    const p = pacificParts(ms);
    return Date.UTC(p.year!, p.month! - 1, p.day!, p.hour!, p.minute!) === local;
  });
  return matches.length === 1 ? matches[0]! : NaN;
}

function scheduledPost(announcedAt: unknown, targetAt: unknown, text: unknown, now: number): Announcement | undefined {
  if (typeof announcedAt !== "string" || typeof text !== "string") return;
  const posted = timestamp(announcedAt);
  const target = timestamp(targetAt);
  if (!(posted <= now && target > posted && target <= posted + TWO_PACIFIC_DAYS)) return;
  const end = deadline(text, posted);
  if (end > now) return { announcedAt, resetsAt: new Date(end).toISOString() };
}

export function codexReset(feed: unknown, now: number): Announcement | undefined {
  const row = (feed as { scheduled?: Record<string, unknown> } | null)?.scheduled;
  if (row?.reset_type !== "regular" || typeof row.tweet_url !== "string" ||
      !/^https:\/\/x\.com\/thsottiaux\/status\/\d+$/.test(row.tweet_url) ||
      typeof row.text !== "string" || /\b(?:only|banked|business|enterprise|pro|plus|free|team|model)\b/i.test(row.text)) return;
  return scheduledPost(row.announced_at, row.scheduled_for, row.text, now);
}

export function announcedReset(feed: unknown, now: number): Announcement | undefined {
  const items = (feed as { items?: unknown[] } | null)?.items;
  if (!Array.isArray(items)) return;
  let latest: Announcement | undefined;
  for (const row of items) {
    if (!row || row.scope !== "all" || row.eventKind !== "scheduled" || row.status !== "active" ||
        row.kind !== "special_global" || row.evidenceClass !== "named_public_source" || row.supersededBy ||
        typeof row.summaryFull !== "string") continue;
    const post = scheduledPost(row.announcedAt, row.targetAt, row.summaryFull, now);
    if (post && (!latest || post.announcedAt > latest.announcedAt)) latest = post;
  }
  return latest;
}

export interface JudgeInput {
  announcement?: Announcement;
  now: number;
  t3: T3Reading;
  /** The hub's allowances; undefined when it was not asked or could not be read. */
  hub?: readonly Allowance[];
  history: readonly HistoryLine[];
  marks: Marks;
  expected?: Expected;
  expectedSince?: number;
  /** Make one message marked as a test, whatever the numbers say. */
  test?: boolean;
}
export interface JudgeResult { allowances: Judged[]; notices: Notice[]; marks: Marks; keep: HistoryLine[]; paceChanges: PaceChange[]; ended: Ended[] }

export function judge({ now, t3, hub = [], history, marks, expected = {}, expectedSince, announcement, test = false }: JudgeInput): JudgeResult {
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
    const wholeWeek = a.kind === "weekly" && a.scope === "";
    const manual = wholeWeek ? expected[a.driver] : undefined;
    const post = wholeWeek && a.driver === "codex" ? announcement : undefined;
    function applies(date: string, since = Date.parse(date)) {
      const promised = Date.parse(date);
      if (resetMs === null || !(promised < resetMs && promised > resetMs - 7 * 24 * HOUR_MS)) return false;
      let peak = 0;
      for (const h of history) {
        if (h.account !== a.key || h.usedPercent == null || Date.parse(h.at) > a.at) continue;
        if (Date.parse(h.at) < since) peak = h.usedPercent;
        else {
          if (peak > h.usedPercent + RESET_FALL) return false;
          peak = Math.max(peak, h.usedPercent);
        }
      }
      return a.at < since || peak <= a.usedPercent + RESET_FALL;
    }
    const plan = manual && applies(manual.resetsAt, expectedSince) ? manual
      : post && applies(post.resetsAt, refillSince(post)) ? { resetsAt: post.resetsAt, keep: 10 } : undefined;
    const early = plan && Date.parse(plan.resetsAt) > now ? plan : undefined;
    const held = plan?.keep ?? 0;
    const end = early ? Date.parse(early.resetsAt) : resetMs;
    const mayUse = end !== null && end > a.at ? Math.max(0, rest - held) / ((end - a.at) / HOUR_MS) : null;
    const headroom = mayUse !== null && burn.rate !== null ? mayUse - burn.rate : null;
    const paceKey = `${a.key}:pace`;
    const saved = marks[paceKey];
    const told = saved && "side" in saved && a.resetsAt !== null && sameReset(a.resetsAt, saved.resetsAt) && a.usedPercent >= saved.usedPercent - RESET_FALL ? saved : undefined;
    const over = saved && "side" in saved && saved.side !== "in" && !told && a.resetsAt !== null ? saved : undefined; // it was outside when its period ended
    const paced = end !== null && end > a.at && rest > 0;
    const range = paced ? rangeOf({ a, history, end, keep: held, told }) : undefined;
    const belowTen = resetMs !== null && rest > 0 && rest < LOW_PERCENT && resetMs - now > 24 * HOUR_MS;
    // With no reset time there is no "until its reset", so there is nothing to say.
    const stage: WarningStage | undefined = a.resetsAt === null ? undefined : rest === 0 ? "used up" : belowTen ? "below-10" : undefined;
    const state: Judged["state"] = stage === "used up" ? "used up" : stage !== undefined || range?.side === "too fast" ? "low" : "ok";
    const log: Judged = {
      name: `${owner} ${thing}`, key: a.key, driver: a.driver, kind: a.kind, scope: a.scope, state, left: rest,
      perDay: burn.rate === null ? null : Number((burn.rate * 24).toFixed(2)),
      perHour: burn.rate === null ? null : Number(burn.rate.toFixed(2)),
      mayUsePerHour: mayUse === null ? null : Number(mayUse.toFixed(2)),
      headroomPerHour: headroom === null ? null : Number(headroom.toFixed(2)),
      basisHours: burn.basis === null ? null : Number(burn.basis.hours.toFixed(2)),
      ...(a.kind === "weekly" && (!a.scope || a.sessionLeft != null) ? { sessionLeft: a.sessionLeft ?? null, sessionResetsAt: a.sessionResetsAt ?? null } : {}),
      ...(range ? { range: { side: range.side, perHour: range.perHour === null ? null : Number(range.perHour.toFixed(2)), hours: range.hours === null ? null : Number(range.hours.toFixed(2)), mayUsePerHour: Number(range.mayUse.toFixed(2)) } } : {}),
      ...(early ? { expected: early } : held ? { heldBack: held } : {}),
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
      // Its reset came: the last word was to shift, so say that this is over.
      const targets: NoticeRole[] = ["coordinator"];
      paceChanges.push({ name: j.log.name, from: over.side, to: "in", reset: true, minutes: Math.round((a.at - over.since) / 60_000) });
      const mark: PaceMark = { side: "in", since: a.at, resetsAt: a.resetsAt!, usedPercent: a.usedPercent };
      paceNotices.push({ key: paceKey, name: j.log.name, mark, targets, text: `${j.name} has reset: ${j.left}% left${range ? `, may use ${range.mayUse.toFixed(range.mayUse < 1 ? 2 : 1)} points an hour` : ""}. What was said about its pace is over.` });
      keptPace[paceKey] = { ...mark, pending: targets };
      continue;
    }
    // No pace to judge, or its twin speaks for it: what was told stays.
    if (!range || range.perHour === null || !speaksOfPace.includes(j)) {
      if (told) keptPace[paceKey] = told;
      continue;
    }
    const was = told?.side ?? "in";
    const { pending, ...before } = told ?? { side: "in" as const, since: a.at };
    const mark: PaceMark = { ...before, resetsAt: a.resetsAt!, usedPercent: a.usedPercent };
    let targets: NoticeRole[] | undefined;
    if (range.side !== was) {
      paceChanges.push({ name: j.log.name, from: was, to: range.side, minutes: Math.round((now - (range.side === "in" ? mark.since : a.at - range.hours! * HOUR_MS)) / 60_000) });
      targets = ["coordinator"];
      if (range.earlyClear) mark.earlyClear = true;
      else delete mark.earlyClear;
      mark.side = range.side;
      mark.since = now;
    } else if (pending?.length) {
      targets = pending;
      if (pending.includes("coordinator")) paceChanges.push({ name: j.log.name, from: was, to: was, retry: true, minutes: Math.round((now - mark.since) / 60_000) });
    }
    if (targets) paceNotices.push({ key: paceKey, name: j.log.name, mark, targets, text: paceText(j, mark) });
    if (targets) keptPace[paceKey] = { ...mark, pending: targets };
    else if (mark.side !== "in" || (mark.earlyClear && a.at - mark.since < SLOW.most * HOUR_MS)) keptPace[paceKey] = mark;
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
    keep: test ? [] : usable.map((a): HistoryLine => ({ at: new Date(a.at).toISOString(), account: a.key, usedPercent: a.usedPercent, resetsAt: a.resetsAt, ...(a.sessionLeft != null ? { sessionLeft: a.sessionLeft, sessionResetsAt: a.sessionResetsAt } : {}) })).filter((h) => !seen.has(`${h.account} ${Date.parse(h.at)}`)),
  };
}
