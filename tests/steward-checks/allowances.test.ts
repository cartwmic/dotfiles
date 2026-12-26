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
  it("runs out before its reset at the recent pace (~2 hours) and exposes driver, key, basisHours and 5h session window", () => {
    const reading = t3(account("claudeAgent", [{ kind: "session", label: "Session", used: 22, resetsAt: at(3) }, { used: 60 }]));
    const r = run(reading, { history: earlier(reading, 24, 36, 1) }); // 1 point an hour, 40 left, 72 hours to go
    assert.deepEqual(texts(r), ["At the pace of the last 2 hours, Claude's weekly allowance runs out on Friday 25 December at 04:00, before it resets on Saturday 26 December at 12:00. It has 40% left; uses 1.0 points an hour, may use 0.6."]);
    assert.deepEqual(r.allowances, [{
      name: "Claude weekly allowance", key: reading!.allowances[0]!.key, driver: "claudeAgent", kind: "weekly", scope: "",
      state: "low", left: 40, perDay: 24, perHour: 1, mayUsePerHour: 0.56, headroomPerHour: -0.44, basisHours: 2,
      sessionLeft: 78, sessionResetsAt: at(3), runsOutAt: at(40), resetsAt: RESET, readingAt: at(0), ageMinutes: 0, source: "t3",
    }]);
  });

  it("lasts until its reset: nothing", () => {
    const reading = t3(account("claudeAgent", [{ used: 60 }]));
    assert.deepEqual(texts(run(reading, { history: earlier(reading, 24, 48, 0.5) })), []); // 40 left at 0.5 an hour is 80 hours
  });

  it("has too few readings for a pace: under 1 hour gives none, 1 hour and 2 hours do", () => {
    const reading = t3(account("claudeAgent", [{ used: 60 }]));
    assert.equal(run(reading, { history: [{ at: at(-0.8), account: reading!.allowances[0]!.key, usedPercent: 59, resetsAt: RESET }] }).allowances[0]!.perDay, null);
    const one = run(reading, { history: earlier(reading, 1, 59, 1) });
    assert.equal(one.allowances[0]!.perHour, 1);
    assert.equal(one.allowances[0]!.basisHours, 1);
    assert.deepEqual(texts(one), ["At the pace of the last hour, Claude's weekly allowance runs out on Friday 25 December at 04:00, before it resets on Saturday 26 December at 12:00. It has 40% left; uses 1.0 points an hour, may use 0.6."]);
    const two = run(reading, { history: earlier(reading, 2, 58, 1) });
    assert.equal(two.allowances[0]!.perDay, 24);
    assert.equal(two.allowances[0]!.perHour, 1);
    assert.equal(two.allowances[0]!.mayUsePerHour, 0.56);
    assert.equal(two.allowances[0]!.headroomPerHour, -0.44);
    assert.equal(two.allowances[0]!.basisHours, 2);
    assert.deepEqual(texts(two), ["At the pace of the last 2 hours, Claude's weekly allowance runs out on Friday 25 December at 04:00, before it resets on Saturday 26 December at 12:00. It has 40% left; uses 1.0 points an hour, may use 0.6."]);
  });

  it("tracks current concurrency after a slowdown or shift (Dec 25 replay: 05:20Z -> 06:58Z) instead of lagging behind a 24h average", () => {
    const replayNow = Date.parse("2026-12-25T06:58:40.657Z");
    const claudeReset = "2026-12-26T02:00:00.000Z";
    const agyReset = "2026-12-26T22:04:19.000Z";
    const codexReset = "2026-12-26T22:21:07.000Z";
    const reading = t3(
      account("claudeAgent", [{ used: 84, resetsAt: claudeReset }], { checkedAt: "2026-12-25T06:58:40.656Z" }),
      account("antigravity", [{ kind: "session", label: "Session", used: 93, resetsAt: "2026-12-25T08:00:00.000Z" }, { used: 45.63584327697754, resetsAt: agyReset }], { checkedAt: "2026-12-25T06:57:49.446Z" }),
      account("codex", [{ used: 87, resetsAt: codexReset }], { checkedAt: "2026-12-25T06:58:40.657Z" }),
    );
    const [claude, agy, codex] = reading!.allowances;
    const history: HistoryLine[] = [
      // Earlier heavy Google & Claude burn, quiet Codex (~3h earlier)
      { at: "2026-12-25T04:35:22.619Z", account: claude!.key, usedPercent: 81, resetsAt: claudeReset },
      { at: "2026-12-25T04:07:45.729Z", account: agy!.key, usedPercent: 33.464282751083374, resetsAt: agyReset },
      { at: "2026-12-25T04:35:22.621Z", account: codex!.key, usedPercent: 79, resetsAt: codexReset },
      // Concurrency shift (~95.04m Google, ~98.24m Claude & Codex): Google & Claude slowed, Codex ramped up
      { at: "2026-12-25T05:20:26.093Z", account: claude!.key, usedPercent: 83, resetsAt: claudeReset },
      { at: "2026-12-25T05:22:47.220Z", account: agy!.key, usedPercent: 44.59874629974365, resetsAt: agyReset },
      { at: "2026-12-25T05:20:26.094Z", account: codex!.key, usedPercent: 80, resetsAt: codexReset },
    ];
    const r = judge({ now: replayNow, t3: reading, history, marks: {} });
    const byDriver = Object.fromEntries(r.allowances.map((a) => [a.driver, a]));
    // Exact recorded Dec 25 06:58Z headroom figures: Google +0.74, Claude +0.23, Codex -3.94, and no stale Google warning.
    assert.equal(byDriver.antigravity!.state, "ok");
    assert.equal(byDriver.claudeAgent!.state, "ok");
    assert.equal(byDriver.codex!.state, "low");
    assert.equal(byDriver.antigravity!.headroomPerHour, 0.74);
    assert.equal(byDriver.claudeAgent!.headroomPerHour, 0.23);
    assert.equal(byDriver.codex!.headroomPerHour, -3.94);
    assert.equal(byDriver.antigravity!.sessionLeft, 7);
    assert.equal(r.notices.length, 1);
    assert.equal(r.notices[0]!.name, "Codex weekly allowance");
  });

  it("fast burn two hours after a reset warns with hourly rate and allowed rate; a quiet night or sub-1-point dips raise nothing", () => {
    const hot = t3(account("antigravity", [{ used: 20, resetsAt: at(42) }]));
    const afterHotReset: HistoryLine[] = [
      { at: at(-4), account: hot!.allowances[0]!.key, usedPercent: 42, resetsAt: at(42) }, // before early reset
      { at: at(-2), account: hot!.allowances[0]!.key, usedPercent: 3, resetsAt: at(42) },
      { at: at(-1), account: hot!.allowances[0]!.key, usedPercent: 11.5, resetsAt: at(42) },
    ];
    const warned = run(hot, { history: afterHotReset });
    assert.equal(warned.allowances[0]!.perHour, 8.5);
    assert.equal(warned.allowances[0]!.mayUsePerHour, 1.9);
    assert.equal(warned.allowances[0]!.headroomPerHour, -6.6);
    assert.match(texts(warned)[0]!, /^At the pace of the last 2 hours, Antigravity's weekly allowance runs out .* It has 80% left; uses 8\.5 points an hour, may use 1\.9\.$/);

    // Quiet night with sub-1-point dips: pace is computed across the dip, headroom is positive, no warning.
    const quiet = t3(account("antigravity", [{ used: 2.0, resetsAt: at(42) }]));
    const quietHistory: HistoryLine[] = [
      { at: at(-6), account: quiet!.allowances[0]!.key, usedPercent: 42, resetsAt: at(42) }, // before early reset
      { at: at(-5), account: quiet!.allowances[0]!.key, usedPercent: 0.4, resetsAt: at(42) },
      { at: at(-2), account: quiet!.allowances[0]!.key, usedPercent: 1.5, resetsAt: at(42) },
      { at: at(-1), account: quiet!.allowances[0]!.key, usedPercent: 1.1, resetsAt: at(42) }, // 0.4-point dip: jitter, not a reset
    ];
    const ok = run(quiet, { history: quietHistory });
    assert.deepEqual(texts(ok), []);
    assert.equal(ok.allowances[0]!.perHour, 0.25);
    assert.equal(ok.allowances[0]!.mayUsePerHour, 2.33);
    assert.equal(ok.allowances[0]!.headroomPerHour, 2.08);

    // Close rates that would match at 1 decimal show 2 decimals so the cut stays clear.
    const close = t3(account("codex", [{ used: 73, resetsAt: at(45) }])); // 27 / 45 = 0.60/h
    const closeWarn = run(close, { history: [{ at: at(-2), account: close!.allowances[0]!.key, usedPercent: 71.74, resetsAt: at(45) }] }); // 0.63/h
    assert.match(texts(closeWarn)[0]!, /uses 0\.63 points an hour, may use 0\.60\.$/);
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

  it("an early pace warning does not eat the later below-10% warning", () => {
    const busy = t3(account("claudeAgent", [{ used: 2, resetsAt: at(166) }]));
    const key = busy!.allowances[0]!.key;
    const pace = run(busy, { history: [{ at: at(-2), account: key, usedPercent: 0, resetsAt: at(166) }] });
    assert.equal(pace.notices.length, 1);
    assert.equal(pace.notices[0]!.mark.stage, "pace");
    // Still running fast above 10% left: no second pace warning.
    const stillFast = run(t3(account("claudeAgent", [{ used: 30, resetsAt: at(166) }])), {
      marks: marksOf(pace),
      history: [{ at: at(-2), account: key, usedPercent: 25, resetsAt: at(166) }],
    });
    assert.deepEqual(texts(stillFast), []);
    // Later drops below 10% with more than a day to go: the below-10% warning still comes once.
    const below10 = run(t3(account("claudeAgent", [{ used: 92, resetsAt: at(58) }])), {
      marks: { [key]: { ...pace.notices[0]!.mark, resetsAt: at(58) } },
      history: [{ at: at(-2), account: key, usedPercent: 91.8, resetsAt: at(58) }],
    });
    assert.equal(below10.notices.length, 1);
    assert.equal(below10.notices[0]!.mark.stage, "below-10");
    assert.match(texts(below10)[0]!, /has 8% left/);
    assert.deepEqual(texts(run(t3(account("claudeAgent", [{ used: 95, resetsAt: at(58) }])), { marks: marksOf(below10) })), []);
    // Exhaustion still warns once.
    assert.equal(texts(run(t3(account("claudeAgent", [{ used: 100, resetsAt: at(58) }])), { marks: marksOf(below10) })).length, 1);
    // A small downward wobble across 90% after a below-10% warning (e.g. Antigravity 90.4 -> 89.9 -> 90.4) never repeats the warning.
    const wobbleFirst = run(t3(account("antigravity", [{ used: 90.4, resetsAt: at(58) }])));
    assert.equal(wobbleFirst.notices[0]!.mark.stage, "below-10");
    const wobbleDip = run(t3(account("antigravity", [{ used: 89.9, resetsAt: at(58) }])), { marks: marksOf(wobbleFirst) });
    assert.deepEqual(texts(wobbleDip), []);
    assert.deepEqual(texts(run(t3(account("antigravity", [{ used: 90.4, resetsAt: at(58) }])), { marks: marksOf(wobbleDip) })), []);
    // A legacy "low" mark saved at <=90% used (from before "pace" existed) still lets the below-10% warning fire;
    // a legacy "low" mark saved above 90% upgrades to "below-10" and also survives a dip across 90%.
    const legacyMarks: Marks = { [key]: { stage: "low", resetsAt: at(58), usedPercent: 80 } };
    const upgraded = run(t3(account("claudeAgent", [{ used: 92, resetsAt: at(58) }])), { marks: legacyMarks });
    assert.equal(upgraded.notices.length, 1);
    assert.equal(upgraded.notices[0]!.mark.stage, "below-10");
    const legacyBelow10: Marks = { [key]: { stage: "low", resetsAt: at(58), usedPercent: 90.4 } };
    const legacyDip = run(t3(account("claudeAgent", [{ used: 89.9, resetsAt: at(58) }])), { marks: legacyBelow10 });
    assert.deepEqual(texts(run(t3(account("claudeAgent", [{ used: 90.4, resetsAt: at(58) }])), { marks: marksOf(legacyDip) })), []);
    // A pending below-10% retry uses fresh run-out forecast text even once <24h remain (stage shifts from "below-10" to "pace").
    const pendingLow: Marks = { [key]: { stage: "below-10", resetsAt: at(23), usedPercent: 92, pending: ["coordinator"], pendingText: "old reassurance", pendingName: "Claude weekly allowance" } };
    const retried = run(t3(account("claudeAgent", [{ used: 96, resetsAt: at(23) }])), {
      marks: pendingLow,
      history: [{ at: at(-2), account: key, usedPercent: 92, resetsAt: at(23) }],
    });
    assert.deepEqual(retried.notices.map((n) => n.targets), [["coordinator"]]);
    assert.match(retried.notices[0]!.text, /runs out .* uses 2\.0 points an hour, may use 0\.2\.$/);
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

  it("a missing reading keeps the mark until its reset has passed, retries pending roles, and drops stale forecasts when back within budget", () => {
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
    // When a fresh reading shows the allowance is back within budget ("ok"), no outdated forecast is sent,
    // even if a later reading goes stale; if it goes low again, only the missed role gets the fresh warning.
    const burst = t3(account("claudeAgent", [{ used: 4, resetsAt: at(60) }]));
    const burstWarn = run(burst, { history: [{ at: at(-2), account: burst!.allowances[0]!.key, usedPercent: 0, resetsAt: at(60) }] });
    const burstKey = burstWarn.notices[0]!.key;
    const burstPending: Marks = { [burstKey]: { ...burstWarn.notices[0]!.mark, pending: ["coordinator"], pendingText: burstWarn.notices[0]!.text, pendingName: burstWarn.notices[0]!.name } };
    const calmed = t3(account("claudeAgent", [{ used: 3.8, resetsAt: at(60) }], { checkedAt: at(1) }));
    const calmRun = run(calmed, { now: Date.parse(at(1)), marks: burstPending, history: [{ at: at(-2), account: burstKey, usedPercent: 0, resetsAt: at(60) }, { at: at(0), account: burstKey, usedPercent: 4, resetsAt: at(60) }] });
    assert.deepEqual(calmRun.notices, [], "no outdated forecast once a fresh reading is ok");
    assert.deepEqual(run(undefined, { now: Date.parse(at(2)), marks: calmRun.marks }).notices, [], "still no outdated forecast if the next reading is unavailable");
    const hotAgain = t3(account("claudeAgent", [{ used: 20, resetsAt: at(60) }], { checkedAt: at(3) }));
    const hotRun = run(hotAgain, { now: Date.parse(at(3)), marks: calmRun.marks, history: [{ at: at(-2), account: burstKey, usedPercent: 0, resetsAt: at(60) }] });
    assert.deepEqual(hotRun.notices.map((n) => n.targets), [["coordinator"]], "only the missed role receives the fresh warning");
    assert.match(hotRun.notices[0]!.text, /It has 80% left;/, "uses the fresh forecast, not the old one");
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

  it("Cursor's two names each count when only one of them runs out early", () => {
    const pair = t3(account("cursor", [{ kind: "monthly", label: "Cursor Models", used: 60 }, { kind: "monthly", label: "Overall", used: 60 }]));
    assert.deepEqual(run(pair, { history: earlier(pair, 24, 36, 1) }).notices.map((n) => n.name), ["Cursor monthly Cursor Models allowance"]);
  });

  it("Claude's week and its Fable week are two allowances, also while their numbers are the same", () => {
    const pair = (used: number) => t3(account("claudeAgent", [{ label: "Fable", used }, { used }]));
    assert.deepEqual(run(pair(60), { history: earlier(pair(60), 24, 36, 1) }).notices.map((n) => n.name), ["Claude weekly Fable allowance"]);
    assert.deepEqual(run(pair(95)).notices.map((n) => n.name), ["Claude weekly Fable allowance", "Claude weekly allowance"]);
  });

  it("no message, log line, kept reading or mark holds an address", () => {
    const r = run(t3(account("codex", [{ used: 95 }])));
    assert.doesNotMatch(JSON.stringify([r, marksOf(r)]), /@/);
  });
});

describe("the test message", () => {
  it("starts with TEST, shows a real number and leaves every mark as it was", () => {
    const reading = t3(account("claudeAgent", [{ used: 3 }]), account("cursor", [{ kind: "monthly", label: "Overall", used: 8 }]));
    assert.deepEqual(texts(run(reading, { test: true })), ["TEST: nothing is wrong, this only shows that allowance warnings arrive here. Cursor's monthly allowance has 92% left and resets on Saturday 26 December at 12:00."]);
    assert.match(texts(run(undefined, { test: true }))[0]!, /^TEST: .* No allowance could be read just now\.$/);
  });
});
