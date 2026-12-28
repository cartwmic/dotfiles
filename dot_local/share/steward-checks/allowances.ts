import { createHash } from "node:crypto";
import { burnRate, sameReset } from "./burn-rate.ts";
import type { HistoryLine } from "./burn-rate.ts";
import type { AccountLimits } from "./limits-hub.ts";

const HOUR_MS = 3_600_000;
const MAX_AGE_MS = 2 * HOUR_MS;
const HUB_REFRESH_AGE_MS = 10 * 60_000;
const LOW_PERCENT = 10;
const RESET_FALL = 1;
const PACE = { lookBackHours: 6, recentTargetHours: 1.5, leastHistoryHours: 1, resetFall: RESET_FALL };

const PROVIDERS: Record<string, string> = { claudeAgent: "Claude", codex: "Codex", cursor: "Cursor", antigravity: "Antigravity" };
const HUB_DRIVERS: Record<string, string> = { claude: "claudeAgent", codex: "codex" };

export interface Allowance {
  key: string;
  driver: string;
  account: string;
  provider: string;
  plan: string;
  kind: "weekly" | "monthly";
  scope: string;
  usedPercent: number;
  resetsAt: string | null;
  sessionLeft?: number | null;
  sessionResetsAt?: string | null;
  at: number;
  source: "t3" | "hub";
}
export type NoticeRole = "main" | "coordinator";
export type WarningStage = "below-10" | "used up";
const STAGE_RANK: Record<WarningStage, number> = { "below-10": 1, "used up": 2 };
export interface Mark {
  stage: WarningStage;
  resetsAt: string;
  usedPercent: number;
  pending?: NoticeRole[];
  pendingText?: string;
  pendingName?: string;
}
export type Marks = Record<string, Mark>;
export type Expected = Record<string, { resetsAt: string; keep: number }>;

export interface Judged {
  name: string;
  key?: string;
  driver?: string;
  kind?: "weekly" | "monthly";
  scope?: string;
  state: "ok" | "low" | "used up" | "not known";
  why?: string;
  left?: number;
  perDay?: number | null;
  perHour?: number | null;
  mayUsePerHour?: number | null;
  headroomPerHour?: number | null;
  basisHours?: number | null;
  sessionLeft?: number | null;
  sessionResetsAt?: string | null;
  expected?: { resetsAt: string; keep: number };
  heldBack?: number;
  runsOutAt?: string | null;
  resetsAt?: string | null;
  readingAt?: string;
  ageMinutes?: number;
  source?: "t3" | "hub";
}
export interface Ended { name: string; left: number; readingAt: string; resetsAt: string | null }
export interface Notice { key: string; mark: Mark; name: string; text: string; targets?: NoticeRole[] }

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const textOf = (v: unknown): string => (typeof v === "string" ? v.trim() : "");
const hash = (...parts: string[]): string => createHash("sha256").update(parts.join("\n")).digest("hex").slice(0, 16);
const scopeOf = (label: string): string => (/^overall$/i.test(label) ? "" : label.replace(/\b(weekly|monthly)\b/i, "").replace(/^\s*·\s*/, "").trim());
const timeOf = (v: unknown): string | null => (typeof v === "string" && !Number.isNaN(Date.parse(v)) ? new Date(v).toISOString() : null);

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
      const short = windows.find((x) => x.kind === "session" && textOf(x.label).replace(/\bsession$/i, "").trim() === scope && Number.isFinite(x.usedPercent));
      const session = w.kind === "weekly" && (short || !scope)
        ? { sessionLeft: short ? Math.max(0, Number((100 - Number(short.usedPercent)).toFixed(2))) : null, sessionResetsAt: short ? timeOf(short.resetsAt) : null } : {};
      allowances.push({ key: hash(driver, owner, w.kind, scope), driver, account: owner, provider, plan: textOf(account.plan).replace(/ (subscription|account)$/i, ""), kind: w.kind, scope, usedPercent: w.usedPercent, resetsAt: timeOf(w.resetsAt), ...session, at, source: "t3" });
      ids.push(id);
    }
  }
  const shared = repeated(allowances);
  return { allowances: allowances.map((a, i) => (shared.has(a.key) ? { ...a, key: hash(a.key, ids[i]!), account: ids[i]! } : a)), unread };
}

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

function ownerOf(a: Allowance, all: readonly Allowance[]): string {
  const twin = all.some((b) => b !== a && b.driver === a.driver && b.account !== a.account && b.kind === a.kind && b.scope === a.scope);
  if (!twin) return a.provider;
  return a.plan ? `${a.provider} (${a.plan})` : `one ${a.provider} account`;
}

export interface JudgeInput {
  now: number;
  t3: T3Reading;
  hub?: readonly Allowance[];
  history: readonly HistoryLine[];
  marks: Marks;
  expected?: Expected;
  expectedSince?: number;
  test?: boolean;
}
export interface JudgeResult { allowances: Judged[]; notices: Notice[]; marks: Marks; keep: HistoryLine[]; ended: Ended[] }

export function judge({ now, t3, hub = [], history, marks, expected = {}, expectedSince, test = false }: JudgeInput): JudgeResult {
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
    const left = rest === 0 ? 0 : Math.max(1, Math.round(rest));
    const resetMs = a.resetsAt === null ? null : Date.parse(a.resetsAt);
    const plan = a.kind === "weekly" && a.scope === "" ? expected[a.driver] : undefined;
    const promised = plan && Date.parse(plan.resetsAt);
    const inWeek = promised !== undefined && resetMs !== null && promised < resetMs && promised > resetMs - 7 * 24 * HOUR_MS;
    let renewed = false;
    if (inWeek) {
      const since = expectedSince ?? promised;
      let peak = 0;
      for (const h of history) {
        if (h.account !== a.key || h.usedPercent == null || Date.parse(h.at) > a.at) continue;
        if (Date.parse(h.at) < since) peak = h.usedPercent;
        else {
          if (peak > h.usedPercent + RESET_FALL) renewed = true;
          peak = Math.max(peak, h.usedPercent);
        }
      }
      renewed ||= a.at >= since && peak > a.usedPercent + RESET_FALL;
    }
    const current = inWeek && !renewed;
    const early = current && promised > now ? plan : undefined;
    const held = current ? plan!.keep : 0;
    const end = early ? Date.parse(early.resetsAt) : resetMs;
    const mayUse = end !== null && end > a.at ? Math.max(0, rest - held) / ((end - a.at) / HOUR_MS) : null;
    const headroom = mayUse !== null && burn.rate !== null ? mayUse - burn.rate : null;
    const belowTen = resetMs !== null && rest > 0 && rest < LOW_PERCENT && resetMs - now > 24 * HOUR_MS;
    const stage: WarningStage | undefined = a.resetsAt === null ? undefined : rest === 0 ? "used up" : belowTen ? "below-10" : undefined;
    const state: Judged["state"] = stage === "used up" ? "used up" : stage !== undefined ? "low" : "ok";
    const log: Judged = {
      name: `${owner} ${thing}`, key: a.key, driver: a.driver, kind: a.kind, scope: a.scope, state, left: rest,
      perDay: burn.rate === null ? null : Number((burn.rate * 24).toFixed(2)),
      perHour: burn.rate === null ? null : Number(burn.rate.toFixed(2)),
      mayUsePerHour: mayUse === null ? null : Number(mayUse.toFixed(2)),
      headroomPerHour: headroom === null ? null : Number(headroom.toFixed(2)),
      basisHours: burn.basis === null ? null : Number(burn.basis.hours.toFixed(2)),
      ...(a.kind === "weekly" && (!a.scope || a.sessionLeft != null) ? { sessionLeft: a.sessionLeft ?? null, sessionResetsAt: a.sessionResetsAt ?? null } : {}),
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
    return { a, log, stage, text, amount, name };
  });

  const kept: Record<string, Mark> = {};
  for (const [key, mark] of Object.entries(marks)) {
    if (!mark || !("stage" in mark) || !(mark.stage in STAGE_RANK)) continue;
    const a = usable.find((u) => u.key === key);
    if (a === undefined) {
      if (Date.parse(mark.resetsAt) > now) kept[key] = mark;
    } else if (a.resetsAt !== null && sameReset(a.resetsAt, mark.resetsAt) && a.usedPercent >= mark.usedPercent - RESET_FALL) {
      kept[key] = { ...mark, resetsAt: a.resetsAt, usedPercent: a.usedPercent };
    }
  }

  const equal = (x: Allowance, y: Allowance): boolean => x.driver === "cursor" && y.driver === "cursor" && x.account === y.account && x.kind === y.kind && x.usedPercent === y.usedPercent && x.resetsAt === y.resetsAt;
  type Row = (typeof judged)[number];
  const spokenFor = (x: Row, same: (y: Row) => boolean): boolean => judged.some((y) => y !== x && equal(x.a, y.a) && same(y) && (y.a.scope === "" ? x.a.scope !== "" : x.a.scope !== "" && y.a.scope < x.a.scope));
  const speaks = judged.filter((x) => !spokenFor(x, (y) => x.stage === y.stage));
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
  const notices = [...stageNotices, ...retryNotices];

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
    marks: test ? marks : kept,
    ended: test ? [] : ended,
    keep: test ? [] : usable.map((a): HistoryLine => ({ at: new Date(a.at).toISOString(), account: a.key, usedPercent: a.usedPercent, resetsAt: a.resetsAt, ...(a.sessionLeft != null ? { sessionLeft: a.sessionLeft, sessionResetsAt: a.sessionResetsAt } : {}) })).filter((h) => !seen.has(`${h.account} ${Date.parse(h.at)}`)),
  };
}
