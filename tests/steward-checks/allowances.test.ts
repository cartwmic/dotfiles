// Which allowances need a warning, and the words of it, as a table of cases. Pure: no clock, no files, no T3, no hub.
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { announcedReset, codexReset, fromHub, fromT3, judge, needsHub } from "../../dot_local/share/steward-checks/allowances.ts";
import type { JudgeInput, Marks } from "../../dot_local/share/steward-checks/allowances.ts";
import { forecast } from "../../dot_local/share/steward-checks/job-pace.ts";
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
      sessionLeft: 78, sessionResetsAt: at(3), range: { side: "too fast", perHour: 1, hours: 8, mayUsePerHour: 0.56 }, runsOutAt: at(40), resetsAt: RESET, readingAt: at(0), ageMinutes: 0, source: "t3",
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
      const r = judge({ now: NOW + h * HOUR, t3: reading, history: history.slice(-220), marks, expected }); // a day and a half of it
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
    const { heard } = live("codex", { hours: 7, start: 10, resetHour: 165, expected: CODEX, rate: (h) => (h >= 2 && h < 3.5 ? 8 : 3) });
    assert.deepEqual(heard.map((m) => m.to), ["coordinator", "coordinator"], JSON.stringify(heard));
    assert.ok(heard[0]!.h > 2 && heard[0]!.h <= 3, `heard at ${heard[0]!.h}`);
    assert.match(heard[0]!.text, /^Codex's weekly allowance is used too fast: \d\.\d points an hour over the last 1\.\d hours, may use 3\.\d\. Shift about \d\.\d points an hour away from it\. It has \d\d% left and runs out on .* at this pace; the reset expected on Thursday 24 December at 12:00 \(keeping 10%\)\.$/);
    assert.match(heard[1]!.text, /^Codex's weekly allowance is back in its range: /);
  });

  it("too slow: the Coordinator hears how much room there is, once, and Main hears nothing", () => {
    const { heard } = live("codex", { hours: 6, start: 10, resetHour: 165, expected: CODEX, rate: () => 0.5 });
    assert.deepEqual(heard.map((m) => m.to), ["coordinator"]);
    assert.match(heard[0]!.text, /is used too slowly: .* There is room for about \d\.\d\d? points an hour more\. At this pace \d\d% is left over; /);
  });

  it("Claude at its even 0.6 points an hour stays quiet although every step is a whole point; three times that is told", () => {
    assert.deepEqual(live("claudeAgent", { hours: 30, start: 1, resetHour: 166, rate: () => 0.6 }).heard, []);
    const { heard } = live("claudeAgent", { hours: 14, start: 1, resetHour: 166, rate: (h) => (h < 8 ? 0.6 : 2) });
    assert.match(heard[0]!.text, /too fast/);
    assert.ok(heard[0]!.h <= 12, `heard at ${heard[0]!.h}`);
  });

  it("the picker and warning share the promise and keep the cushion after a missed reset", () => {
    const reading = t3(account("codex", [{ used: 40 }]));
    const may = (resetsAt: string) => run(reading, { expected: { codex: { resetsAt, keep: 10 } }, history: earlier(reading, 6, 34, 1) }).allowances[0]!;
    assert.deepEqual([may(at(10)).range!.mayUsePerHour, may(at(10)).expected], [5, { resetsAt: at(10), keep: 10 }]);
    assert.deepEqual([may(at(10)).mayUsePerHour, may(at(10)).headroomPerHour], [5, 4], "the picker uses the same earlier date");
    assert.deepEqual([may(at(-1)).mayUsePerHour, may(at(-1)).range!.mayUsePerHour, may(at(-1)).heldBack], [0.69, 0.69, 10]);
    const renewed = run(t3(account("codex", [{ used: 2 }])), { history: earlier(reading, 6, 34, 1), expected: { codex: { resetsAt: at(-1), keep: 10 } } });
    assert.equal(renewed.allowances[0]!.mayUsePerHour, 1.36, "a measured drop releases the cushion");
    const climbed = run(reading, { history: [...earlier(reading, 6, 34, 1), ...earlier(reading, 1, 2, 0)], expected: { codex: { resetsAt: at(-2), keep: 10 } } });
    assert.equal(climbed.allowances[0]!.heldBack, undefined, "using the new allowance does not bring back the cushion");
    for (const other of [at(-100), at(100)]) assert.deepEqual([may(other).range!.mayUsePerHour, may(other).expected], [0.83, undefined]);
  });

  it("a message that did not arrive is sent again with the numbers of now; when the pace is back by then, that is said", () => {
    const base = { hours: 7, start: 10, resetHour: 165, expected: CODEX, rate: (h: number) => (h >= 2 && h < 4 ? 8 : 3) };
    const late = live("codex", { ...base, deliver: (h) => h > 3.4 });
    assert.deepEqual(late.heard.map((m) => [m.to, m.h > 3.4]), [["coordinator", true], ["coordinator", true]]);
    assert.deepEqual(live("codex", { ...base, deliver: (h) => h > 6.5 }).heard.map((m) => /is back/.test(m.text)), [true]);
  });

  it("logs the minutes to each message, and what was left when a period ended", () => {
    const { changes } = live("codex", { hours: 7, start: 10, resetHour: 165, expected: CODEX, rate: (h) => (h >= 2 && h < 4 ? 8 : 3) });
    assert.deepEqual(changes.map((c) => [c.from, c.to]), [["in", "too fast"], ["too fast", "in"]]);
    assert.ok(changes[0]!.minutes <= 80 && changes[1]!.minutes >= 60, JSON.stringify(changes));
    const now = t3(account("codex", [{ used: 1, resetsAt: at(168) }]));
    const last = { at: at(-0.2), account: now!.allowances[0]!.key, usedPercent: 88, resetsAt: at(-0.1) };
    assert.deepEqual(run(now, { history: [last] }).ended, [{ name: "Codex weekly allowance", left: 12, readingAt: at(-0.2), resetsAt: at(-0.1) }]);
    assert.deepEqual(run(now, { history: [{ ...last, usedPercent: 1, resetsAt: at(168) }] }).ended, []);
  });

  it("Codex at 8 points an hour, may use 3.4 until Saturday 4 pm Pacific with 10% kept: the exact words", () => {
    const now = Date.parse("2026-12-26T02:21:00Z");
    const reading = t3(account("codex", [{ used: 17, resetsAt: "2027-01-01T22:50:30Z" }], { checkedAt: new Date(now).toISOString() }));
    const history = [{ at: new Date(now - 2 * HOUR).toISOString(), account: reading!.allowances[0]!.key, usedPercent: 1, resetsAt: "2027-01-01T22:50:30Z" }];
    const r = run(reading, { now, history, expected: { codex: { resetsAt: "2026-12-27T00:00:00Z", keep: 10 } } });
    assert.deepEqual(texts(r), ["Codex's weekly allowance is used too fast: 8.0 points an hour over the last 2 hours, may use 3.4. Shift about 4.6 points an hour away from it. It has 83% left and runs out on Saturday 26 December at 12:43 at this pace; the reset expected on Sunday 27 December at 00:00 (keeping 10%)."]);
  });

  it("a jump after a quiet day is told as too fast, and small bursts never turn into the opposite message", () => {
    const quiet = live("claudeAgent", { hours: 30, start: 0, resetHour: 168, rate: (h) => (h < 24 ? 0 : 10) });
    assert.match(quiet.heard.at(-1)!.text, /too fast/);
    assert.ok(quiet.heard.find((m) => /too fast/.test(m.text))!.h <= 24.7);
    const { changes } = live("claudeAgent", { hours: 80, start: 0, resetHour: 168, rate: (h) => (h % 10 < 0.5 ? 8 : 0) });
    assert.deepEqual(changes.filter((c) => c.from === "too fast" && c.to === "too slow"), []);
  });

  it("a steady pace gives at most one message about its side in a whole week, whatever it is", () => {
    for (const rate of [0.4, 0.53, 0.7, 1]) assert.ok(live("claudeAgent", { hours: 160, start: 0, resetHour: 168, rate: () => rate }).changes.length <= 1, `${rate}`);
    assert.ok(live("claudeAgent", { hours: 160, start: 0, resetHour: 168, rate: (h) => (h < 24 ? 0.6 : 0.53) }).changes.length <= 1);
    assert.ok(live("claudeAgent", { hours: 160, start: 0, resetHour: 168, rate: (h) => (h < 48 ? 1 : 0.35) }).changes.length <= 3);
    // Jobs with pauses between them, and nights: never a word that is taken back within the hour.
    for (const rate of [(h: number) => (h % 10 < 0.5 ? 12 : 0), (h: number) => (h % 24 < 12 ? 0.9 : 0.3)]) {
      const { changes } = live("claudeAgent", { hours: 60, start: 0, resetHour: 168, rate });
      assert.ok(changes.every((c, i) => i === 0 || c.h - changes[i - 1]!.h >= 1), JSON.stringify(changes));
    }
  });

  it("Cursor's twins give one below-10% message, whatever each one's pace was told as", () => {
    const pair = t3(account("cursor", [{ kind: "monthly", label: "Cursor Models", used: 91, resetsAt: at(40) }, { kind: "monthly", label: "Overall", used: 91, resetsAt: at(40) }]));
    const [models, overall] = pair!.allowances;
    const mark = { side: "too fast" as const, since: NOW - HOUR, resetsAt: at(40), usedPercent: 91 };
    const r = run(pair, { marks: { [`${overall!.key}:pace`]: mark }, history: [models!, overall!].flatMap((a) => [12, 1].map((h) => ({ at: at(-h), account: a.key, usedPercent: h === 12 ? 87.5 : 91, resetsAt: at(40) }))) });
    assert.deepEqual(r.notices.filter((n) => !n.targets).map((n) => n.name), ["Cursor monthly allowance"]);
  });

  it("below 10% and running out: both rates, as before", () => {
    const reading = t3(account("codex", [{ used: 92, resetsAt: at(40) }]));
    const both = run(reading, { history: earlier(reading, 6, 86, 1, at(40)) }).notices.filter((n) => !n.targets);
    assert.deepEqual(both.map((n) => n.text), ["At the pace of the last 2 hours, Codex's weekly allowance runs out on Wednesday 23 December at 20:00, before it resets on Friday 25 December at 04:00. It has 8% left; uses 1.0 points an hour, may use 0.2."]);
  });

  it("a jump counts at once: Claude's first hour of the week of 26 December, 4% at 02:39 and 10% at 02:49", () => {
    const reset = "2027-01-02T02:00:00.000Z";
    const key = t3(account("claudeAgent", [{ used: 0 }]))!.allowances[0]!.key;
    const seen = (time: string, used: number, before: [string, number][], marks: Marks = {}) => {
      const day = (t: string) => `2026-12-26T${t}:00.000Z`;
      return run(t3(account("claudeAgent", [{ used, resetsAt: reset }], { checkedAt: day(time) })), { now: Date.parse(day(time)), marks, history: before.map(([t, u]) => ({ at: day(t), account: key, usedPercent: u, resetsAt: reset })) });
    };
    assert.match(texts(seen("02:49", 10, [["02:39", 4]]))[0]!, /^Claude's weekly allowance is used too fast: /);
    assert.match(texts(seen("02:10", 5, []))[0]!, /too fast/, "the first reading of a week is not blind");
    assert.deepEqual(texts(seen("02:10", 2, [])), [], "two points can be rounding");
    // After ten quiet hours the long windows still look fine; the jump does not.
    assert.match(texts(seen("12:10", 10, [["12:00", 4], ["05:00", 4], ["03:00", 3]]))[0]!, /too fast: 36\.0 points an hour over the last 10 minutes/);
  });

  it("Claude on course to leave a third of its week: the Coordinator hears within half a day how much more can be used", () => {
    const { heard } = live("claudeAgent", { hours: 30, start: 0, resetHour: 168, rate: () => 0.4 });
    assert.equal(heard.length, 1);
    assert.ok(heard[0]!.h <= 12, `heard at ${heard[0]!.h}`);
    assert.match(heard[0]!.text, /^Claude's weekly allowance is used too slowly: 0\.\d\d? points an hour over the last \d+(\.\d)? hours, may use 0\.\d\d?\. There is room for about 0\.\d\d points an hour more\. At this pace \d\d% is left over; it resets on /);
  });

  it("clears slow use on the second separate point of recovery, without repeating the warning", () => {
    const { changes, heard } = live("claudeAgent", { hours: 36, start: 0, resetHour: 168, rate: h => h < 8 ? 0.3 : 0.57 });
    assert.deepEqual(changes.map(c => [Math.round(c.h * 60), c.to]), [[400, "too slow"], [650, "in"]]);
    assert.deepEqual(heard.map(m => m.to), ["coordinator", "coordinator"]);
    assert.match(heard[1]!.text, /back in its range/);
  });

  it("one burst cannot clear a slow warning through the long projection either", () => {
    for (const points of [2, 3]) {
      const { changes } = live("claudeAgent", { hours: 14, start: 0, resetHour: 168, rate: h => h < 8 ? 0.3 : h === 8 ? points * 6 : 0 });
      assert.deepEqual(changes.map(c => c.to), ["too slow"]);
    }
  });

  it("uses only fresh readings after a long pause and two normal steps", () => {
    const { changes } = live("claudeAgent", { hours: 32, start: 0, resetHour: 168, rate: h => h < 20 ? 0 : (h === 20 ? 6 : 2 / 3) });
    assert.deepEqual(changes.map(c => c.to), ["too slow", "in"]);
    assert.equal(Math.round(changes[1]!.h * 60), 1300);
  });

  it("two one-point steps twenty minutes apart can clear a three-point hourly allowance", () => {
    const { changes } = live("codex", { hours: 10, start: 8, resetHour: 40, rate: h => h < 9.5 ? 0 : h === 9.5 ? 6 : 3 });
    assert.deepEqual(changes.map(c => c.to), ["too slow", "in"]);
    assert.equal(changes[1]!.h, 10);
  });

  it("recognizes separate crossings on a fractional allowance", () => {
    const reading = t3(account("antigravity", [{ used: 53.1, resetsAt: at(80) }]));
    const key = reading!.allowances[0]!.key;
    const mark = { side: "too slow" as const, since: NOW - 6 * HOUR, resetsAt: at(80), usedPercent: 52.9 };
    const history = Array.from({ length: 73 }, (_, i) => ({
      account: key, at: at(-i / 6), resetsAt: at(80), usedPercent: i > 11 ? 51.9 : 52.9,
    }));
    const r = run(reading, { marks: { [key + ":pace"]: mark }, history });
    assert.deepEqual(r.paceChanges.map(c => c.to), ["in"]);
  });

  it("warns again on fresh slow use after recovery", () => {
    const { changes } = live("claudeAgent", { hours: 30, start: 0, resetHour: 168, rate: h => h < 8 ? 0.3 : h < 11 ? 0.57 : 0 });
    assert.deepEqual(changes.map(c => c.to), ["too slow", "in", "too slow"]);
    assert.ok(changes[2]!.h > 11);
  });

  it("does not add notices across the 25 pace histories replayed before the change", () => {
    const patterns: [number, (hour: number) => number, number?][] = [
      [1, () => 0.4], [1, () => 0.5], [1, () => 0.53], [1, () => 0.55], [1, () => 0.7],
      [1, h => h < 24 ? 0.6 : 0.53], [3, h => h < 48 ? 1 : 0.35],
      [3, h => h % 10 < 0.5 ? 8 : 0], [50, h => h % 10 < 0.5 ? 10 : 0], [33, h => h % 10 < 0.5 ? 12 : 0],
      [13, h => h % 24 < 12 ? 0.9 : 0.3], [3, h => h < 24 ? 0 : h < 34 ? 3 : 0.5],
      [2, h => h < 8 ? 0.3 : 0.57], [1, h => h < 30 ? 0.6 : 0],
      [1, h => h < 2 ? 0.5 : 3.4, 24], [1, h => h < 2 ? 0.5 : 3.25, 24], [1, h => h < 5 ? 3.6 : 0, 24],
      [1, h => h < 6 ? 0.5 : 4, 20], [1, h => h < 4 ? 0.5 : 4.4, 22],
      [3, () => 0.48], [0, () => 0.57], [2, h => h < 48 ? 0.3 : 0.7], [3, h => h < 48 ? 0.3 : 0.8],
      [3, h => h < 68 ? 0.35 : 3], [2, h => h < 24 ? 0 : h < 24.5 ? 10 : h < 24.7 ? 0 : 12],
    ];
    for (const [before, rate, resetHour = 168] of patterns) {
      const hours = Math.min(165, resetHour - 1);
      const { changes } = live("claudeAgent", { hours, start: 0, resetHour, rate });
      assert.ok(changes.length <= before, JSON.stringify({ rate: String(rate), before, changes }));
    }
  });

  it("too slow clears when projected leftover drops below half the entry threshold, even just below the allowed pace", () => {
    // Slow early (0.25/h), then recovers to 0.68/h: always below mayUse (~0.70–0.91/h), so only the <5% leftover check clears it.
    const { heard } = live("claudeAgent", { hours: 160, start: 0, resetHour: 168, rate: (h) => (h < 40 ? 0.25 : 0.68) });
    assert.ok(heard.some((m) => /too slowly/.test(m.text)), JSON.stringify(heard));
    assert.equal(heard.at(-1)!.text.includes("back in its range"), true, JSON.stringify(heard));
  });

  it("an expected reset leaves the message for less than 10% as it was", () => {
    const text = (expected: JudgeInput["expected"]) => texts(run(t3(account("codex", [{ used: 91, resetsAt: at(100) }])), { expected }));
    assert.equal(text({}).length, 1);
    for (const hours of [20, 30]) assert.deepEqual(text({ codex: { resetsAt: at(hours), keep: 10 } }), text({}));
  });

  it("a reset ends what was said: whoever heard it hears that once", () => {
    const now = t3(account("codex", [{ used: 0, resetsAt: at(168) }]));
    const key = `${now!.allowances[0]!.key}:pace`;
    const mark = { side: "too fast" as const, since: NOW - 5 * HOUR, resetsAt: at(-0.1), usedPercent: 80 };
    const said = run(now, { marks: { [key]: mark } });
    assert.deepEqual(said.notices.map((n) => [n.targets, n.text]), [[["coordinator"], "Codex's weekly allowance has reset: 100% left, may use 0.60 points an hour. What was said about its pace is over."]]);
    assert.deepEqual(texts(run(now, { marks: marksOf(said) })), []);
  });

  it("after a gap without readings nothing is said about a pace that is not known", () => {
    const now = t3(account("codex", [{ used: 40 }]));
    const key = `${now!.allowances[0]!.key}:pace`;
    const mark = { side: "too fast" as const, since: NOW - 30 * HOUR, resetsAt: RESET, usedPercent: 40 };
    const r = run(now, { marks: { [key]: mark } });
    assert.deepEqual([texts(r), r.marks], [[], { [key]: mark }]);
  });

  it("Claude's Fable week is told when it is too fast, and when nobody uses it; so is an unused month", () => {
    const fable = t3(account("claudeAgent", [{ label: "Fable", used: 60 }]));
    assert.match(texts(run(fable, { history: earlier(fable, 24, 36, 1) }))[0]!, /^Claude's weekly Fable allowance is used too fast/);
    assert.match(texts(run(fable, { history: earlier(fable, 24, 60, 0) }))[0]!, /too slowly/);
    const unused = t3(account("codex", [{ used: 0, kind: "monthly", label: "Monthly" }]));
    assert.match(texts(run(unused, { history: earlier(unused, 24, 0, 0) }))[0]!, /too slowly/);
  });

  it("Cursor's two names each count when only one of them is too fast", () => {
    const pair = t3(account("cursor", [{ kind: "monthly", label: "Cursor Models", used: 60 }, { kind: "monthly", label: "Overall", used: 60 }]));
    assert.deepEqual(run(pair, { history: earlier(pair, 24, 36, 1) }).notices.map((n) => n.name), ["Cursor monthly Cursor Models allowance"]);
  });
});

describe("the test message", () => {
  it("starts with TEST, shows a real number and leaves every mark as it was", () => {
    const reading = t3(account("claudeAgent", [{ used: 3 }]), account("cursor", [{ kind: "monthly", label: "Overall", used: 8 }]));
    assert.deepEqual(texts(run(reading, { test: true })), ["TEST: nothing is wrong, this only shows that allowance warnings arrive here. Cursor's monthly allowance has 92% left and resets on Saturday 26 December at 12:00."]);
    assert.match(texts(run(undefined, { test: true }))[0]!, /^TEST: .* No allowance could be read just now\.$/);
  });
});

it("matches each Google weekly allowance to its own session", () => {
  const result = run(t3(account("antigravity", [
    { used: 44 }, { label: "Claude and GPT weekly", used: 52 },
    { kind: "session", label: "Session", used: 16, resetsAt: at(1) },
    { kind: "session", label: "Claude and GPT session", used: 97, resetsAt: at(2) },
  ])));
  assert.deepEqual(result.allowances.map(a => [a.scope, a.sessionLeft, a.sessionResetsAt]), [["",84,at(1)],["Claude and GPT",3,at(2)]]);
});

it("a refill after the promise was recorded cancels it even before the promised time", () => {
  const reading = t3(account("codex", [{ used: 2, resetsAt: at(167) }]));
  for (const previous of [RESET, at(167)]) {
    const history = earlier(reading, 4, 50, 1, previous);
    const expected = { codex: { resetsAt: at(1), keep: 10 } };
    const fresh = run(reading, { expected, expectedSince: NOW - 3 * HOUR, history }).allowances[0]!;
    assert.equal(fresh.expected, undefined);
    assert.equal(fresh.heldBack, undefined);
    assert.equal(fresh.mayUsePerHour, 0.59);
    const before = run(reading, { expected, expectedSince: NOW, history: [...history, ...earlier(reading, 1, 1, 0, at(167))] });
    assert.deepEqual(before.allowances[0]!.expected, expected.codex);
  }
});

describe("Public reset dates", () => {
  const first = { kind: "special_global", scope: "all", eventKind: "scheduled", evidenceClass: "named_public_source", status: "active",
    announcedAt: "2026-12-25T22:49:48.000Z", targetAt: "2026-12-27T00:00:00.000Z", summaryFull: "Second reset landing tomorrow by 4pm PST." };
  const last = { ...first, announcedAt: "2026-12-27T01:21:52.000Z", targetAt: "2026-12-28T08:00:00.000Z",
    summaryFull: "Plus reset got a bit stuck, but done now. Tomorrow there is another one to celebrate the holidays. Lands by 4pm PST." };
  const read = (...items: unknown[]) => announcedReset({ items }, Date.parse(last.announcedAt));
  it("uses the Pacific calendar for tomorrow and ignores guesses and limited resets", () => {
    const scheduled = { reset_type: "regular", tweet_url: "https://x.com/thsottiaux/status/123",
      announced_at: last.announcedAt, scheduled_for: last.targetAt, text: "@someone We will reset again tomorrow" };
    const parse = (change: Record<string, unknown>) => codexReset({ scheduled: { ...scheduled, ...change } }, Date.parse(last.announcedAt));
    assert.equal(parse({})?.resetsAt, last.targetAt);
    assert.equal(parse({ text: "Reset tomorrow by 4pm PST." })?.resetsAt, "2026-12-28T00:00:00.000Z");
    assert.equal(read({ ...last, summaryFull: "Tomorrow, we reset again." })?.resetsAt, last.targetAt);
    for (const text of ["Reset tomorrow?", "Maybe reset tomorrow", "Reset tomorrow at noon", "Reset tomorrow at 3pm",
      "We will reset only Pro by 4pm PST tomorrow.", "Will we reset tomorrow?", "We will not reset tomorrow"]) {
      assert.equal(parse({ text }), undefined, text);
    }
    for (const change of [{ reset_type: "banked" }, { tweet_url: "https://x.com/other/status/123" },
      { announced_at: "2026-12-31T00:00:00.000Z" }, { scheduled_for: "invalid" }]) assert.equal(parse(change), undefined);
    assert.equal(codexReset({ scheduled: null }, NOW), undefined);
  });
  it("keeps Saturday when a newer post hints at daily resets and uses the full post on Sunday", () => {
    const hint = { ...first, eventKind: "intent", announcedAt: "2026-12-26T06:40:48.758Z", summaryFull: "How about I reset every single day for a few days." };
    assert.equal(announcedReset({ items: [hint, first] }, Date.parse("2026-12-26T08:22Z"))?.resetsAt, first.targetAt);
    assert.equal(read(first, last)?.resetsAt, "2026-12-28T00:00:00.000Z");
    assert.equal(read({ ...last, summaryFull: "Reset tomorrow by EOD." })?.resetsAt, last.targetAt);
  });
  it("keeps Saturday's forecast when Friday's refill straddles the second announcement", () => {
    const checkedAt = "2026-12-25T23:08:57.907Z";
    const now = Date.parse(checkedAt);
    const reading = t3(account("codex", [{ used: 0, resetsAt: "2027-01-01T22:50:30.000Z" }], { checkedAt }));
    const history = [{ account: reading!.allowances[0]!.key, at: "2026-12-25T22:08:53.289Z",
      usedPercent: 12, resetsAt: "2027-01-01T15:20:49.000Z" }];
    const announcement = announcedReset({ items: [first] }, now);
    const row = run(reading, { now, history, announcement }).allowances[0]!;
    assert.equal(row.mayUsePerHour, 3.62);
    const budget = forecast(row, [], history, now).reviewBudget(1);
    assert.equal(budget.spare, 89);
    assert.equal(Number(budget.margin.toFixed(2)), 3.62);
  });
  it("rejects invalid dates, hints, narrow offers, competing hours and stale posts", () => {
    for (const change of [{ targetAt: "2026-11-31T23:00:00.000Z" }, { targetAt: null }, { targetAt: "2027-01-06T00:00:00.000Z" },
      { announcedAt: "2026-12-27T02:00:00.000Z" }, { scope: "model" }, { eventKind: "intent" }, { status: "missed" },
      { summaryFull: "Reset tomorrow?" }, { summaryFull: "Reset maybe by 4pm PST." }, { summaryFull: "Reset tomorrow by 4pm PST or 5pm PST." }]) {
      assert.equal(read({ ...last, ...change }), undefined);
    }
    assert.equal(read(first), undefined);
  });
  it("rejects a second time even without a Pacific label, a different date and a cancelled reset", () => {
    for (const summaryFull of [
      "Reset tomorrow by 4pm PST or 6pm.", "Reset tomorrow by 4pm PT on January 4.",
      "Reset will not land by 4pm PST tomorrow.", "Reset tomorrow by midnight UTC.",
      "We may reset by 4pm PST tomorrow.", "Reset by 4pm PST tomorrow or 18:00.",
    ])
      assert.equal(read({ ...last, summaryFull }), undefined, summaryFull);
  });
  it("reads the seven schedules in the December history and ignores completion, policy and intent notices", () => {
    const posts = [
      ["01T06:13:50", "Global reset tomorrow around 4pm PST.", "02T00"],
      ["02T04:44:12", "Tomorrow, we reset again. It will be by EOD.", "03T08"],
      ["11T21:00:18", "Tweet went out at 11:11. Reset lands by 8pm PST.", "12T04"],
      ["19T05:41:43", "Reset landing tomorrow by 4pm PST.", "20T00"],
      ["25T19:39:35", "Reset lands before 1pm PST today.", "25T21"],
      ["25T22:49:48", first.summaryFull, "27T00"],
      ["27T01:21:52", last.summaryFull, "28T00"],
    ] as const;
    for (const [start, summaryFull, end] of posts) {
      const announcedAt = "2026-12-" + start + ".000Z";
      const resetsAt = "2026-12-" + end + ":00:00.000Z";
      const item = { ...first, announcedAt, summaryFull, targetAt: start === "27T01:21:52" ? last.targetAt : resetsAt };
      const saved = announcedReset({ items: [item] }, Date.parse(announcedAt));
      assert.equal(saved?.resetsAt, resetsAt);
      if (["19T05:41:43", "25T19:39:35", "25T22:49:48"].includes(start)) {
        const now = Date.parse(resetsAt) + HOUR;
        const announcement = announcedReset({ items: [{ ...item, status: "missed" }] }, now) ?? saved;
        const reading = t3(account("codex", [{ used: 30, resetsAt: new Date(now + 96 * HOUR).toISOString() }],
          { checkedAt: new Date(now).toISOString() }));
        const row = run(reading, { now, announcement }).allowances[0]!;
        assert.equal(row.expected, undefined);
        assert.equal(row.heldBack, 10);
        assert.equal(forecast(row, [], [], now).reviewBudget(61).spare, -1);
      }
    }
    for (const [time, eventKind] of [
      ["02T04:44:12", "completed"], ["03T07:47:17", "completed"], ["11T19:38:50", "policy_change"],
      ["11T21:15:22", "policy_change"], ["12T04:09:55", "completed"], ["13T18:16:35", "policy_change"],
      ["26T06:40:48", "intent"],
    ]) {
      const posted = Date.parse("2026-12-" + time + ".000Z");
      const item = { ...first, eventKind, announcedAt: new Date(posted).toISOString(), targetAt: null };
      assert.equal(announcedReset({ items: [item] }, posted), undefined);
    }
  });
  it("uses a newer post after a measured refill retires the hand entry", () => {
    const reading = t3(account("codex", [{ used: 6 }]));
    const history = [...earlier(reading, 4, 80, 0).slice(0, 2), ...earlier(reading, 2, 3, 1)];
    const expected = { codex: { resetsAt: at(-2), keep: 15 } };
    const announcement = { announcedAt: at(-1), resetsAt: at(18) };
    const got = run(reading, { history, expected, expectedSince: NOW - 4 * HOUR, announcement }).allowances[0]!;
    assert.deepEqual(got.expected, { resetsAt: at(18), keep: 10 });
  });
  it("honors hand entry, protects ten points after a miss and stops on a real refill", () => {
    const reading = t3(account("codex", [{ used: 30 }]));
    const announcement = { announcedAt: at(-2), resetsAt: at(20) };
    const check = (over: Partial<JudgeInput>) => run(reading, { announcement, ...over }).allowances[0]!;
    assert.equal(check({}).expected?.resetsAt, at(20));
    assert.equal(check({ expected: { codex: { resetsAt: at(25), keep: 8 } } }).expected?.keep, 8);
    assert.equal(check({ announcement: { ...announcement, resetsAt: at(-1) } }).heldBack, 10);
    assert.equal(check({ history: earlier(reading, 1, 90, 0) }).expected, undefined);
  });
});

it("keeps fractional weekly room for spending decisions while rounding the notice", () => {
  const r = run(t3(account("antigravity", [{ used: 96.39249 }])));
  assert.ok(Math.abs(r.allowances[0]!.left! - 3.60751) < 1e-8);
  assert.match(texts(r).join(" "), /4% left/);
});
