// Which allowances need a warning, and the words of it, as a table of cases. Pure: no clock, no files, no T3, no hub.
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { fromHub, fromT3, judge, needsHub } from "../../dot_local/share/steward-checks/allowances.ts";
import type { JudgeInput, Marks } from "../../dot_local/share/steward-checks/allowances.ts";
import type { HistoryLine } from "../../dot_local/share/steward-checks/burn-rate.ts";

process.env.TZ = "UTC"; // the messages show local time; this file runs in a process of its own
const HOUR = 3_600_000;
const NOW = Date.parse("2026-12-23T12:00:00.000Z");
const at = (hours: number): string => new Date(NOW + hours * HOUR).toISOString();
const RESET = at(72); // Saturday 26 December at 12:00

type Window = { kind?: string; label?: string; used: number; resetsAt?: string };
const account = (driver: string, windows: Window[], over: Record<string, unknown> = {}) => ({
  id: `id-${driver}`, driver, displayName: null, email: `${driver}@example.test`, plan: "Some Subscription", ...over,
  limits: { checkedAt: over.checkedAt ?? at(0), windows: windows.map((w) => ({ kind: "weekly", label: "Weekly", resetsAt: RESET, ...w, usedPercent: w.used })) },
});
const t3 = (...accounts: unknown[]) => fromT3(JSON.stringify({ accounts }));
/** Hourly readings from `from` percent `hours` ago up to one hour ago, rising `step` an hour, of the first allowance of `reading`. */
const earlier = (reading: ReturnType<typeof t3>, hours: number, from: number, step: number, resetsAt: string | null = RESET): HistoryLine[] =>
  Array.from({ length: hours }, (_, i) => ({ at: at(i - hours), account: reading!.allowances[0]!.key, usedPercent: from + step * i, resetsAt }));
const run = (reading: ReturnType<typeof t3>, over: Partial<JudgeInput> = {}) => judge({ now: NOW, t3: reading, history: [], marks: {}, ...over });
const texts = (r: ReturnType<typeof run>): string[] => r.notices.map((n) => n.text);
const marksOf = (r: ReturnType<typeof run>): Marks => ({ ...r.marks, ...Object.fromEntries(r.notices.map((n) => [n.key, n.mark])) });

describe("when a message is due", () => {
  it("exposes driver, key, both paces and the 5h session window on the row", () => {
    const reading = t3(account("claudeAgent", [{ kind: "session", label: "Session", used: 22, resetsAt: at(3) }, { used: 60 }]));
    const r = run(reading, { history: earlier(reading, 24, 36, 1) }); // 1 point an hour, 40 left, 72 hours to go
    assert.deepEqual(r.allowances, [{
      name: "Claude weekly allowance", key: reading!.allowances[0]!.key, driver: "claudeAgent", kind: "weekly", scope: "",
      state: "low", left: 40, perDay: 24, perHour: 1, mayUsePerHour: 0.56, headroomPerHour: -0.44, basisHours: 2,
      sessionLeft: 78, sessionResetsAt: at(3), range: { side: "too fast", perHour: 1, hours: 8 }, runsOutAt: at(40), resetsAt: RESET, readingAt: at(0), ageMinutes: 0, source: "t3",
    }]);
  });

  it("the shorter pace for lead picking needs 1 hour of readings", () => {
    const reading = t3(account("claudeAgent", [{ used: 60 }]));
    const one = (hours: number) => run(reading, { history: [{ at: at(-hours), account: reading!.allowances[0]!.key, usedPercent: 59, resetsAt: RESET }] }).allowances[0]!;
    assert.equal(one(0.8).perHour, null);
    assert.deepEqual([one(1).perHour, one(1).mayUsePerHour, one(1).headroomPerHour, one(1).basisHours], [1, 0.56, -0.44, 1]);
  });

  it("below 10% with more than a day to go, and not with less", () => {
    const below = (resetsAt: string, used = 92) => texts(run(t3(account("codex", [{ used, resetsAt }]))));
    assert.deepEqual(below(at(48)), ["Codex's weekly allowance has 8% left and resets on Friday 25 December at 12:00. How long it will last is not known yet."]);
    assert.deepEqual(below(at(23)), []);
    assert.deepEqual(below(at(48), 90), []);
  });

  it("below 10% but slow enough: the message says that it lasts", () => {
    const reading = t3(account("codex", [{ used: 92 }]));
    assert.deepEqual(texts(run(reading, { history: earlier(reading, 24, 91.9, 0) })), ["Codex's weekly allowance has 8% left and resets on Saturday 26 December at 12:00. At the pace of the last 2 hours it lasts until then."]);
  });

  it("is used up", () => {
    assert.deepEqual(texts(run(t3(account("cursor", [{ kind: "monthly", label: "Overall", used: 100 }])))), ["Cursor's monthly allowance is used up. It comes back on Saturday 26 December at 12:00."]);
  });

  it("goes by the exact number, which T3 gives in fractions for Cursor and Antigravity", () => {
    const now = (used: number, marks: Marks = {}) => run(t3(account("antigravity", [{ used, resetsAt: at(48) }])), { marks });
    assert.deepEqual(texts(now(90.4)).length, 1); // 9.6% left is below 10%
    assert.deepEqual(texts(now(90)), []);
    const nearlyOut = now(99.6);
    assert.match(texts(nearlyOut)[0]!, /^Antigravity's weekly allowance has 1% left /);
    assert.match(texts(now(100, marksOf(nearlyOut)))[0]!, /is used up/);
  });

  it("never for a five-hour allowance, or one with no reset time", () => {
    const reading = t3(account("antigravity", [{ kind: "session", label: "Session", used: 100 }, { used: 100, resetsAt: undefined }]));
    const r = run(reading);
    assert.deepEqual(texts(r), []);
    assert.deepEqual(r.allowances.map((a) => a.name), ["Antigravity weekly allowance"]);
  });
});

describe("one message until the reset", () => {
  const reading = (used: number, resetsAt = RESET) => t3(account("codex", [{ used, resetsAt }]));
  const first = run(reading(92));

  it("no second one while it falls, one more when it is used up, then none", () => {
    const later = run(reading(97), { marks: marksOf(first) });
    assert.deepEqual(texts(later), []);
    const empty = run(reading(100), { marks: marksOf(later) });
    assert.equal(texts(empty).length, 1);
    assert.deepEqual(texts(run(reading(100), { marks: marksOf(empty) })), []);
  });

  it("a small wobble across 90% does not repeat the warning, and a mark of the hourly check is dropped", () => {
    const at90 = (used: number, marks: Marks = {}) => run(t3(account("antigravity", [{ used, resetsAt: at(58) }])), { marks });
    const told = at90(90.4);
    const dip = at90(89.9, marksOf(told));
    assert.deepEqual(texts(dip), []);
    assert.deepEqual(texts(at90(90.4, marksOf(dip))), []);
    const key = told.notices[0]!.key;
    const old = { [key]: { stage: "pace", resetsAt: at(58), usedPercent: 80 } } as unknown as Marks;
    assert.deepEqual([texts(at90(92, old)).length, at90(80, old).marks], [1, {}]);
  });

  it("a reset time that moves by seconds is the same reset", () => {
    assert.deepEqual(texts(run(reading(93, new Date(Date.parse(RESET) + 20_000).toISOString()), { marks: marksOf(first) })), []);
  });

  it("a new message after the reset", () => {
    assert.equal(texts(run(reading(92, at(72 + 168)), { marks: marksOf(first) })).length, 1);
  });

  it("an early reset, with the same reset time, clears the mark, also when use has climbed since the message", () => {
    const climbed = run(reading(97), { marks: marksOf(first) });
    const reset = run(reading(94), { marks: marksOf(climbed) }); // 97 -> 94 is a fall, though 94 is above the 92 it was told at
    assert.equal(texts(reset).length, 1);
    assert.deepEqual(run(reading(2), { marks: marksOf(climbed) }).marks, {});
  });

  it("a fall of less than a point is rounding, not a reset", () => {
    assert.deepEqual(texts(run(reading(91.5), { marks: marksOf(first) })), []);
  });

  it("no pace across an early reset: under an hour gives none, 1 to 2 hours after gives the new pace", () => {
    const now = reading(20);
    const before = earlier(now, 6, 50, 1).slice(0, 4); // up to 53% three hours ago, then a free reset
    const halfHourAfter = [{ at: at(-0.5), account: now!.allowances[0]!.key, usedPercent: 18, resetsAt: RESET }];
    assert.equal(run(now, { history: [...before, ...halfHourAfter] }).allowances[0]!.perDay, null);
    const twoHoursAfter = [2, 1].map((h) => ({ at: at(-h), account: now!.allowances[0]!.key, usedPercent: 20 - h, resetsAt: RESET }));
    assert.equal(run(now, { history: [...before, ...twoHoursAfter] }).allowances[0]!.perDay, 24);
  });

  it("a missing reading keeps the mark until its reset has passed, retries pending roles, and drops them at an early reset", () => {
    const marks = marksOf(first);
    assert.deepEqual(run(undefined, { marks }).marks, marks);
    assert.deepEqual(run(undefined, { marks, now: Date.parse(RESET) + 1 }).marks, {});
    // A pending role survives an unavailable reading and emits a retry notice only for that role.
    const key = first.notices[0]!.key;
    const pendingMarks: Marks = { [key]: { ...first.notices[0]!.mark, pending: ["coordinator"], pendingText: first.notices[0]!.text, pendingName: first.notices[0]!.name } };
    const retried = run(undefined, { marks: pendingMarks });
    assert.deepEqual(retried.notices.map((n) => [n.targets, n.text]), [[["coordinator"], first.notices[0]!.text]]);
    // An early reset drops a pending mark immediately, so a later shortage warns all roles again.
    const afterFreeReset = run(reading(2), { marks: pendingMarks });
    assert.deepEqual([afterFreeReset.marks, afterFreeReset.notices], [{}, []]);
    const laterHigh = run(reading(95), { marks: afterFreeReset.marks });
    assert.equal(laterHigh.notices.length, 1);
    assert.equal(laterHigh.notices[0]!.targets, undefined);
  });
});

describe("which reading is used", () => {
  it("an old one, or one from before its reset, is not known; Claude and Codex then need the hub, the others do not", () => {
    for (const [over, window, why] of [[{ checkedAt: at(-3) }, {}, "the reading is 3.0 hours old"], [{ checkedAt: at(-1) }, { resetsAt: at(-0.5) }, "it has reset since the reading"]] as const) {
      for (const driver of ["claudeAgent", "codex", "cursor", "antigravity"]) {
        const reading = t3(account(driver, [{ used: 100, ...window }], over));
        const r = run(reading);
        assert.deepEqual([texts(r), r.keep], [[], []]);
        assert.deepEqual(r.allowances.map((a) => [a.state, a.why, a.perHour, a.mayUsePerHour, a.headroomPerHour]), [["not known", why, null, null, null]]);
        assert.equal(needsHub(reading, NOW), driver === "claudeAgent" || driver === "codex", driver);
      }
    }
    assert.equal(needsHub(t3(account("codex", [{ used: 1 }], { checkedAt: at(-10 / 60) })), NOW), false, "ten minutes is still fresh");
    assert.equal(needsHub(t3(account("codex", [{ used: 1 }], { checkedAt: at(-11 / 60) })), NOW), true, "past ten minutes asks the hub");
    assert.equal(needsHub(t3(account("antigravity", [{ used: 1 }], { checkedAt: at(-1) })), NOW), false, "Antigravity is not on the hub");
  });

  it("past ten minutes: hub wins when it answers, a repeated checkedAt stays visible with its age without counting for pace, and an older T3 copy after a hub read is rejected", () => {
    const staleT3 = t3(account("claudeAgent", [{ used: 83 }], { checkedAt: at(-52 / 60) }), account("codex", [{ used: 80 }], { checkedAt: at(-52 / 60) }));
    const hub = fromHub([
      { name: "claudeAgent@example.test", provider: "claude", failure: null, windows: [{ label: "Weekly", usedPercent: 84, resetsAt: RESET }] },
      { name: "codex@example.test", provider: "codex", failure: null, windows: [{ label: "Weekly", usedPercent: 83, resetsAt: RESET }] },
    ], NOW);
    assert.equal(needsHub(staleT3, NOW), true);
    const withHub = run(staleT3, { hub });
    assert.deepEqual(withHub.allowances.map((a) => [a.name, a.source, a.left, a.ageMinutes]), [
      ["Claude weekly allowance", "hub", 16, 0],
      ["Codex weekly allowance", "hub", 17, 0],
    ]);
    // If the hub does not answer, a first-seen reading under two hours still falls back to T3.
    const noHubFirst = run(staleT3);
    assert.deepEqual(noHubFirst.allowances.map((a) => [a.name, a.source, a.left, a.ageMinutes]), [
      ["Claude weekly allowance", "t3", 17, 52],
      ["Codex weekly allowance", "t3", 20, 52],
    ]);
    // On a later scan with the exact same checkedAt still under two hours (e.g. Antigravity or hub down),
    // the latest reading stays visible with its honest age, is not stored again, and does not count as a new point for pace.
    const repeated = run(staleT3, { now: NOW + 46 * 60_000, history: noHubFirst.keep });
    assert.deepEqual(repeated.allowances.map((a) => [a.name, a.state, a.left, a.ageMinutes, a.perHour]), [
      ["Claude weekly allowance", "ok", 17, 98, null],
      ["Codex weekly allowance", "ok", 20, 98, null],
    ]);
    assert.deepEqual(repeated.keep, []);
    // If a newer hub reading was already recorded and the hub is later down, the strictly older T3 copy is not used.
    const afterHub = run(staleT3, { now: NOW + 46 * 60_000, history: withHub.keep });
    assert.deepEqual(afterHub.allowances.map((a) => [a.name, a.state, a.why]), [
      ["Claude weekly allowance", "not known", "older than the last reading (1.6 hours old)"],
      ["Codex weekly allowance", "not known", "older than the last reading (1.6 hours old)"],
    ]);
  });

  it("the hub's number goes on with the history and the mark of T3's", () => {
    const old = t3(account("claudeAgent", [{ used: 50 }, { used: 1, label: "Fable" }], { checkedAt: at(-3) }));
    const hub = fromHub([{ name: "claudeAgent@example.test", provider: "claude", failure: null, windows: [{ label: "Session", usedPercent: 99, resetsAt: at(2) }, { label: "Weekly", usedPercent: 60, resetsAt: RESET }, { label: "Weekly · Fable", usedPercent: 2, resetsAt: RESET }] }], NOW);
    assert.deepEqual(hub.map((a) => a.key), old!.allowances.map((a) => a.key));
    const r = run(old, { hub, history: earlier(old, 24, 36, 1) });
    assert.deepEqual(r.allowances.map((a) => [a.name, a.state, a.source, a.perDay, a.sessionLeft]), [["Claude weekly allowance", "low", "hub", 24, 1], ["Claude weekly Fable allowance", "ok", "hub", null, undefined]]);
  });

  it("anything that is not T3's reply is no reading", () => {
    for (const text of ["", "null", "[]", "{}", '{"accounts":{}}', "Error: no server"]) assert.equal(fromT3(text), undefined, text);
    const odd = fromT3(JSON.stringify({ accounts: [null, 7, {}, { driver: "codex" }, { driver: "codex", limits: { checkedAt: "x", windows: [{}] } }, account("codex", [{ used: Number.NaN }])] }));
    assert.deepEqual(odd!.allowances, []);
    assert.deepEqual(texts(run(odd)), []);
  });
});

describe("telling allowances apart", () => {
  it("two Codex accounts with a weekly and a monthly one: two histories, two marks, two names", () => {
    const reading = t3(account("codex", [{ used: 95 }], { id: "a", email: "a@example.test" }), account("codex", [{ used: 95, kind: "monthly", label: "Monthly" }], { id: "b", email: "b@example.test" }));
    const r = run(reading);
    assert.deepEqual(r.notices.map((n) => n.name), ["Codex weekly allowance", "Codex monthly allowance"]);
    assert.equal(new Set(r.keep.map((h) => h.account)).size, 2);
  });

  it("two with the same kind get their plan, and stay apart even under one address", () => {
    const reading = t3(account("codex", [{ used: 95 }], { id: "a", plan: "ChatGPT Pro Subscription" }), account("codex", [{ used: 96 }], { id: "b", plan: "ChatGPT Free Subscription" }));
    const r = run(reading);
    assert.deepEqual(r.notices.map((n) => n.name), ["Codex (ChatGPT Pro) weekly allowance", "Codex (ChatGPT Free) weekly allowance"]);
    assert.equal(Object.keys(marksOf(r)).length, 2);
    const same = { name: "one@example.test", provider: "codex" as const, failure: null, windows: [{ label: "Weekly", usedPercent: 95, resetsAt: RESET }] };
    assert.deepEqual(fromHub([same, same], NOW), [], "the hub cannot say which is which, so neither is used");
  });

  it("Cursor's one allowance under two names is one message", () => {
    const pair = (models: number) => t3(account("cursor", [{ kind: "monthly", label: "Cursor Models", used: models }, { kind: "monthly", label: "Overall", used: 95 }]));
    assert.deepEqual(run(pair(95)).notices.map((n) => n.name), ["Cursor monthly allowance"]);
    assert.deepEqual(run(pair(97)).notices.map((n) => n.name), ["Cursor monthly Cursor Models allowance", "Cursor monthly allowance"]);
  });

  it("no message, log line, kept reading or mark holds an address", () => {
    const r = run(t3(account("codex", [{ used: 95 }])));
    assert.doesNotMatch(JSON.stringify([r, marksOf(r)]), /@/);
  });
});

describe("the pace against its good range", () => {
  /** Whole-point readings every ten minutes through `judge`, as the watchdog does it; `rate` gives the points an hour at an hour. All sends succeed. */
  function live(driver: string, { hours, start, resetHour, rate, expected = {}, deliver = () => true }: { hours: number; start: number; resetHour: number; rate: (h: number) => number; expected?: JudgeInput["expected"]; deliver?: (h: number) => boolean }) {
    let marks: Marks = {};
    const history: HistoryLine[] = [];
    const heard: { h: number; to: string; text: string }[] = [];
    const changes: { h: number; from: string; to: string; minutes: number }[] = [];
    let used = start;
    for (let i = 0; i <= hours * 6; i += 1) {
      const h = i / 6;
      const reading = t3(account(driver, [{ used: Math.floor(used + 1e-9), resetsAt: at(resetHour) }], { checkedAt: at(h) }));
      const r = judge({ now: NOW + h * HOUR, t3: reading, history, marks, expected });
      history.push(...r.keep);
      marks = r.marks;
      for (const c of r.paceChanges) changes.push({ h, from: c.from, to: c.to, minutes: c.minutes });
      for (const n of r.notices) {
        if (!deliver(h)) continue;
        const { pending: _, ...told } = n.mark;
        marks[n.key] = told;
        heard.push({ h: Number(h.toFixed(1)), to: n.targets?.join("+") ?? "both", text: n.text });
      }
      used += rate(h) / 6;
    }
    return { heard, changes };
  }
  const CODEX = { codex: { resetsAt: at(24), keep: 10 } }; // the free reset, long before the account's own

  it("Codex at 8 points an hour with 3.3 allowed until the expected reset: the Coordinator hears it within the hour, and once more when it is back", () => {
    const { heard } = live("codex", { hours: 7, start: 10, resetHour: 160, expected: CODEX, rate: (h) => (h >= 2 && h < 4 ? 8 : 3) });
    assert.deepEqual(heard.map((m) => m.to), ["coordinator", "coordinator"], JSON.stringify(heard));
    assert.ok(heard[0]!.h > 2 && heard[0]!.h <= 3, `heard at ${heard[0]!.h}`);
    assert.match(heard[0]!.text, /^Codex's weekly allowance is used too fast: \d\.\d points an hour over the last 1\.\d hours, may use 3\.\d\. Shift about \d\.\d points an hour away from it\. It has \d\d% left and runs out on .* at this pace; the reset expected on Thursday 24 December at 12:00 \(keeping 10%\)\.$/);
    assert.match(heard[1]!.text, /^Codex's weekly allowance is back in its range: /);
  });

  it("too slow: the Coordinator hears how much room there is, and Main only after shifting had two windows to work", () => {
    const { heard } = live("codex", { hours: 6, start: 10, resetHour: 160, expected: CODEX, rate: () => 0.5 });
    assert.deepEqual(heard.map((m) => m.to), ["coordinator", "main"]);
    assert.match(heard[0]!.text, /is used too slowly: .* There is room for about \d\.\d points an hour more\. At this pace \d\d% is left over; /);
    assert.match(heard[1]!.text, /is still used too slowly/);
    assert.ok(heard[1]!.h - heard[0]!.h >= 2, JSON.stringify(heard.map((m) => m.h)));
  });

  it("Main hears that it is back only when Main had heard that it was outside", () => {
    const { heard } = live("codex", { hours: 9, start: 10, resetHour: 160, expected: CODEX, rate: (h) => (h < 6 ? 0.5 : 4) });
    assert.deepEqual(heard.map((m) => m.to), ["coordinator", "main", "coordinator+main"]);
  });

  it("Claude at its even 0.6 points an hour stays quiet although every step is a whole point; three times that is told", () => {
    assert.deepEqual(live("claudeAgent", { hours: 30, start: 1, resetHour: 166, rate: () => 0.6 }).heard, []);
    const { heard } = live("claudeAgent", { hours: 14, start: 1, resetHour: 166, rate: (h) => (h < 8 ? 0.6 : 2) });
    assert.match(heard[0]!.text, /too fast/);
    assert.ok(heard[0]!.h <= 12, `heard at ${heard[0]!.h}`);
  });

  it("an expected reset that has passed, or is later than the account's, does not count; its mark ends with the real reset", () => {
    const reading = t3(account("codex", [{ used: 40 }]));
    const may = (resetsAt: string) => run(reading, { expected: { codex: { resetsAt, keep: 10 } } }).allowances[0]!;
    assert.deepEqual([may(at(10)).mayUsePerHour, may(at(10)).expected], [5, { resetsAt: at(10), keep: 10 }]);
    for (const other of [at(-1), at(100)]) assert.deepEqual([may(other).mayUsePerHour, may(other).expected], [0.83, undefined]);
  });

  it("a message that did not arrive is sent again with the numbers of now, and not at all when the pace is back", () => {
    const base = { hours: 7, start: 10, resetHour: 160, expected: CODEX, rate: (h: number) => (h >= 2 && h < 4 ? 8 : 3) };
    const late = live("codex", { ...base, deliver: (h) => h > 3.4 });
    assert.deepEqual(late.heard.map((m) => [m.to, m.h > 3.4]), [["coordinator", true], ["coordinator", true]]);
    assert.deepEqual(live("codex", { ...base, deliver: (h) => h > 6.5 }).heard, []);
  });

  it("logs the minutes to each message, and what was left when a period ended", () => {
    const { changes } = live("codex", { hours: 7, start: 10, resetHour: 160, expected: CODEX, rate: (h) => (h >= 2 && h < 4 ? 8 : 3) });
    assert.deepEqual(changes.map((c) => [c.from, c.to]), [["in", "too fast"], ["too fast", "in"]]);
    assert.ok(changes[0]!.minutes <= 40 && changes[1]!.minutes >= 60, JSON.stringify(changes));
    const now = t3(account("codex", [{ used: 1, resetsAt: at(168) }]));
    const last = { at: at(-0.2), account: now!.allowances[0]!.key, usedPercent: 88, resetsAt: at(-0.1) };
    assert.deepEqual(run(now, { history: [last] }).ended, [{ name: "Codex weekly allowance", left: 12, readingAt: at(-0.2), resetsAt: at(-0.1) }]);
    assert.deepEqual(run(now, { history: [{ ...last, usedPercent: 1, resetsAt: at(168) }] }).ended, []);
  });

  it("Claude's Fable week and an allowance nobody uses have no pace of their own", () => {
    const fable = t3(account("claudeAgent", [{ label: "Fable", used: 5 }]));
    assert.equal(run(fable, { history: earlier(fable, 24, 5, 0) }).allowances[0]!.range, undefined);
    const unused = t3(account("codex", [{ used: 0, kind: "monthly", label: "Monthly" }]));
    assert.deepEqual(texts(run(unused, { history: earlier(unused, 24, 0, 0) })), []);
  });
});

describe("the test message", () => {
  it("starts with TEST, shows a real number and leaves every mark as it was", () => {
    const reading = t3(account("claudeAgent", [{ used: 3 }]), account("cursor", [{ kind: "monthly", label: "Overall", used: 8 }]));
    assert.deepEqual(texts(run(reading, { test: true })), ["TEST: nothing is wrong, this only shows that allowance warnings arrive here. Cursor's monthly allowance has 92% left and resets on Saturday 26 December at 12:00."]);
    assert.match(texts(run(undefined, { test: true }))[0]!, /^TEST: .* No allowance could be read just now\.$/);
  });
});
