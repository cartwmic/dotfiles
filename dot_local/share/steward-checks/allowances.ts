// The weekly and monthly allowances T3 shows, and which of them need a warning. Pure: no I/O, no clock. allowance-check.ts gives it the readings, the kept history and what was already told.
//
// - A reading counts while it is at most 2 hours old, its reset has not passed, and (past 10 minutes) it is not older than a reading already recorded. For Claude and Codex, T3 copies older than 10 minutes ask the account hub first, falling back to T3 if the hub does not answer. A repeated `checkedAt` is never stored again or counted as a new point for the pace, while keeping the latest reading visible with its age. Five-hour allowances are left out: they come back by themselves.
// - An allowance is "low" when it would run out before its reset at its recent pace (newest same-reset reading at least 1.5 hours old, up to 6 hours back, falling back to oldest >= 1 hour old, via burn-rate.ts), or has less than 10% left with more than a day to go. It is "used up" at 0%. Both go by the exact number; only the number in the text is rounded.
// - At most one pace warning, one below-10% warning, and one used-up warning per allowance until its reset, so an early short busy spell cannot eat the below-10% warning later. A reset can come early (a free one was used): then the used share falls. That starts a new period, with no pace across the fall and no memory of the old message.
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
/** Warning escalation within one reset period: pace-only run-out, below-10% shortage, then exhausted. */
export type WarningStage = "pace" | "below-10" | "used up";
/** Legacy marks written before `"pace"` and `"below-10"` existed stored both as `"low"`. */
export type SavedWarningStage = WarningStage | "low";
const STAGE_RANK: Record<WarningStage, number> = { pace: 1, "below-10": 2, "used up": 3 };
/** One warning that was sent (or still pending for some roles after a partial send). `usedPercent` follows the readings, so a fall shows. */
export interface Mark {
  stage: SavedWarningStage;
  resetsAt: string;
  usedPercent: number;
  /** Roles still waiting for this notice after a failed send; omitted once every target received it. */
  pending?: NoticeRole[];
  pendingText?: string;
  pendingName?: string;
}
export type Marks = Record<string, Mark>;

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
  runsOutAt?: string | null;
  resetsAt?: string | null;
  readingAt?: string;
  ageMinutes?: number;
  source?: "t3" | "hub";
}
export interface Notice { key: string; mark: Mark; name: string; text: string; targets?: NoticeRole[] }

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

export interface JudgeInput {
  now: number;
  t3: T3Reading;
  /** The hub's allowances; undefined when it was not asked or could not be read. */
  hub?: readonly Allowance[];
  history: readonly HistoryLine[];
  marks: Marks;
  /** Make one message marked as a test, whatever the numbers say. */
  test?: boolean;
}
export interface JudgeResult { allowances: Judged[]; notices: Notice[]; marks: Marks; keep: HistoryLine[] }

export function judge({ now, t3, hub = [], history, marks, test = false }: JudgeInput): JudgeResult {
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
    const hoursToReset = a.resetsAt !== null && Date.parse(a.resetsAt) > a.at ? (Date.parse(a.resetsAt) - a.at) / HOUR_MS : null;
    const mayUse = hoursToReset !== null && hoursToReset > 0 ? rest / hoursToReset : null;
    const headroom = mayUse !== null && burn.rate !== null ? mayUse - burn.rate : null;
    const early = burn.shortByHours !== null;
    const belowTen = a.resetsAt !== null && rest > 0 && rest < LOW_PERCENT && Date.parse(a.resetsAt) - now > 24 * HOUR_MS;
    // With no reset time there is no "before its reset" and no "until its reset", so there is nothing to say.
    const stage: WarningStage | undefined = a.resetsAt === null ? undefined : rest === 0 ? "used up" : belowTen ? "below-10" : early ? "pace" : undefined;
    const state: Judged["state"] = stage === undefined ? "ok" : stage === "used up" ? "used up" : "low";
    const log: Judged = {
      name: `${owner} ${thing}`, key: a.key, driver: a.driver, kind: a.kind, scope: a.scope, state, left,
      perDay: burn.rate === null ? null : Number((burn.rate * 24).toFixed(2)),
      perHour: burn.rate === null ? null : Number(burn.rate.toFixed(2)),
      mayUsePerHour: mayUse === null ? null : Number(mayUse.toFixed(2)),
      headroomPerHour: headroom === null ? null : Number(headroom.toFixed(2)),
      basisHours: burn.basis === null ? null : Number(burn.basis.hours.toFixed(2)),
      ...(a.kind === "weekly" && a.scope === "" ? { sessionLeft: a.sessionLeft ?? null, sessionResetsAt: a.sessionResetsAt ?? null } : {}),
      runsOutAt: burn.runOutAt, resetsAt: a.resetsAt, readingAt: new Date(a.at).toISOString(), ageMinutes: Math.round((now - a.at) / 60_000), source: a.source,
    };
    const name = `${owner}'s ${thing}`.replace(/^one /, "One ");
    const spanHours = burn.basis !== null ? Math.round(burn.basis.hours) : 0;
    const period = burn.basis !== null && burn.basis.hours < 18 ? (spanHours <= 1 ? "the last hour" : `the last ${spanHours} hours`) : "the last day";
    const amount = `${name} has ${left}% left${a.resetsAt === null ? "" : ` and resets on ${day(a.resetsAt)}`}.`;
    const cut = early && burn.rate !== null && mayUse !== null ? (() => { const [u, m] = fmtRates(burn.rate, mayUse); return `; uses ${u} points an hour, may use ${m}`; })() : "";
    const text = rest === 0 ? `${name} is used up. It comes back on ${day(a.resetsAt ?? now)}.`
      : early ? `At the pace of ${period}, ${name.replace(/^One /, "one ")} runs out on ${day(burn.runOutAt!)}, before it resets on ${day(a.resetsAt!)}. It has ${left}% left${cut}.`
      : `${amount} ${burn.rate === null ? "How long it will last is not known yet." : `At the pace of ${period} it lasts until then.`}`;
    return { a, log, stage, text, amount };
  });

  // A mark holds until the allowance's reset. A reading that is missing now changes nothing; a moved reset or a fall in use ends it.
  // A legacy `"low"` mark (from before `"pace"` and `"below-10"` existed) upgrades once by its saved share, so later dips on a `"below-10"` mark can never downgrade it.
  const kept: Record<string, Mark & { stage: WarningStage }> = {};
  for (const [key, rawMark] of Object.entries(marks)) {
    const stage: WarningStage = rawMark.stage === "low" ? (rawMark.usedPercent <= 100 - LOW_PERCENT ? "pace" : "below-10") : rawMark.stage;
    const mark: Mark & { stage: WarningStage } = { ...rawMark, stage };
    const a = usable.find((u) => u.key === key);
    if (a === undefined) {
      if (Date.parse(mark.resetsAt) > now) kept[key] = mark;
    } else if (a.resetsAt !== null && sameReset(a.resetsAt, mark.resetsAt) && a.usedPercent >= mark.usedPercent - RESET_FALL) {
      kept[key] = { ...mark, resetsAt: a.resetsAt, usedPercent: a.usedPercent };
    }
  }

  // Cursor shows one allowance under two names while they are equal: the plain one speaks for both, unless only one of them needs a warning.
  const equal = (x: Allowance, y: Allowance): boolean => x.driver === "cursor" && y.driver === "cursor" && x.account === y.account && x.kind === y.kind && x.usedPercent === y.usedPercent && x.resetsAt === y.resetsAt;
  const speaks = judged.filter(({ a, stage }) => !judged.some(({ a: b, stage: other }) => b !== a && equal(a, b) && stage === other && (b.scope === "" ? a.scope !== "" : a.scope !== "" && b.scope < a.scope)));
  const freshNotices = speaks
    .filter(({ a, stage }) => stage !== undefined && (kept[a.key] === undefined || STAGE_RANK[stage] > STAGE_RANK[kept[a.key]!.stage]))
    .map(({ a, log, stage, text }): Notice => ({ key: a.key, name: log.name, text, mark: { stage: stage!, resetsAt: a.resetsAt!, usedPercent: a.usedPercent } }));
  const freshKeys = new Set(freshNotices.map((n) => n.key));
  const retryNotices: Notice[] = [];
  for (const [key, mark] of Object.entries(kept)) {
    if (!mark.pending?.length || freshKeys.has(key)) continue;
    const seenNow = judged.find(({ a }) => a.key === key);
    if (seenNow && seenNow.log.state === "ok") {
      // Fresh reading is back within budget: drop stale saved wording so we never send an outdated forecast;
      // keep `pending` so only the missed role(s) receive a fresh warning if it turns low again.
      const { pendingText: _, ...rest } = mark;
      kept[key] = rest;
      continue;
    }
    const current = seenNow && (mark.stage === "used up" ? seenNow.stage === "used up" : seenNow.log.state === "low") ? seenNow : undefined;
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
  const notices = [...freshNotices, ...retryNotices];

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
    marks: kept,
    keep: test ? [] : usable.map((a): HistoryLine => ({ at: new Date(a.at).toISOString(), account: a.key, usedPercent: a.usedPercent, resetsAt: a.resetsAt })).filter((h) => !seen.has(`${h.account} ${Date.parse(h.at)}`)),
  };
}
