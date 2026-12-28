import { announce, jobLog, rotation, eligibleModels, modelStatus, refused } from "../../dot_local/share/steward-checks/job-dispatch.ts";
import { readFileSync, mkdtempSync, rmSync, openSync, closeSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import assert from "node:assert/strict";
import { it } from "node:test";
import { account, choose, forecast, pool, availableAccounts, fillEstimates, nextSlot, comparison } from "../../dot_local/share/steward-checks/job-pace.ts";
import type { Turn } from "../../dot_local/share/steward-checks/job-pace.ts";
import type { Judged } from "../../dot_local/share/steward-checks/allowances.ts";

const hour = 3600000;
const now = Date.parse("2026-12-26T07:00:00Z");
const time = (h: number) => new Date(now + h * hour).toISOString();
const row: Judged = {
  name: "weekly",
  state: "ok",
  key: "k",
  driver: "codex",
  kind: "weekly",
  scope: "",
  readingAt: time(0),
  left: 60,
  mayUsePerHour: 3,
  perHour: 1,
  resetsAt: time(120),
  expected: { resetsAt: time(16), keep: 10 },
};
const history = [-2, -1, 0].map((n) => ({
  at: time(n),
  account: "k",
  usedPercent: 40 + n,
  resetsAt: time(120),
  sessionLeft: 30 - 5 * n,
  sessionResetsAt: time(4),
}));
const done: Turn = { id: "done", start: now - 2 * hour, end: now, kind: "lead", finished: true };
const lead = (id: string): Turn => ({ ...done, id, start: now - hour / 8, end: now, finished: false });
it("shows a completed job estimate and distinguishes players from leads", () => {
  const a = forecast(row, [done], history, now);
  assert.deepEqual(choose([a], "lead")?.quote, { ms: 2 * hour, cost: 2, count: 1 });
  assert.equal(choose([a], "player"), undefined);
});
it("counts work spanning a renewal and sends the next job elsewhere or keeps it waiting", () => {
  const previous = history.map((h) => ({ ...h, at: time((Date.parse(h.at) - now) / hour - 1), resetsAt: time(-0.05) }));
  const readings = [...previous, { ...history[2]!, usedPercent: 0, resetsAt: time(168) }];
  const renewed = { ...row, expected: undefined, left: 100, resetsAt: time(168), perHour: null, mayUsePerHour: 100 / 168 };
  const past = { ...done, start: now - 5 * hour, end: now - hour };
  const samples = [{ ...previous[0]!, at: time(-5) }, ...readings];
  const idle = forecast(renewed, [past], samples, now);
  const busy = forecast(renewed, [past, { ...lead("A"), end: null }], samples, now);
  assert.equal(choose([idle], "lead")?.key, "codex");
  assert.ok(busy.pending > 0);
  const overlong = forecast(renewed, [past, { ...lead("A"), start: now - hour * 6, end: null }], samples, now);
  assert.ok(overlong.recent > 0);
  const spare = forecast({ ...row, driver: "claudeAgent" }, [done], history, now);
  assert.ok(choose([busy], "lead"));
  const tight = forecast({ ...renewed, left: 3 }, [past, { ...lead("A"), end: null }], samples, now);
  assert.equal(choose([tight], "lead"), undefined);
  assert.equal(choose([tight, spare], "lead")?.key, "claudeAgent");
});
it("Google Claude cannot borrow Gemini's short allowance", () => {
  const a = { ...row, driver: "antigravity", scope: "Claude and GPT", sessionLeft: 2, sessionResetsAt: time(4) };
  assert.equal(pool("antigravity", "claude-example"), account(a));
  assert.notEqual(pool("antigravity", "gemini-example"), account(a));
  assert.equal(choose([forecast(a, [done], history, now)], "lead"), undefined);
  assert.equal(choose([forecast({ ...a, sessionLeft: 25 }, [done], history, now)], "lead"), undefined);
  assert.ok(choose([forecast({ ...a, sessionLeft: 30 }, [done], history, now)], "lead"));
});
it("a start reserves its account until a newer reading", () => {
  const dest = forecast(row, [done], history, now);
  const starts = [{ key: dest.key, at: time(0), cost: 1 }];
  assert.equal(choose(availableAccounts([dest], starts), "lead"), undefined);
  assert.equal(choose(availableAccounts([{ ...dest, at: now + 1 }], starts), "lead"), undefined);
  assert.equal(choose(availableAccounts([{ ...dest, at: now + 1, reflectedAt: now + 1, now: now + hour }], starts), "lead")?.key, dest.key);
});

it("an idle full week fits a whole lead, then waits until its cost is earned back", () => {
  const a = forecast({ ...row, expected: undefined, left: 100, perHour: 0, mayUsePerHour: 100 / 168, resetsAt: time(168) }, [done], history, now);
  const pick = choose([a], "lead");
  assert.ok(pick);
  const start = [{ key: "codex", at: time(0), cost: pick.quote.cost }];
  const fresh = { ...a, at: now + 1 };
  assert.equal(nextSlot(a, pick.quote.cost, now), now + 3.36 * hour);
  assert.equal(availableAccounts([{ ...fresh, now: now + hour }], start).length, 0);
  assert.equal(availableAccounts([{ ...fresh, now: now + 4 * hour, recent: 0.5 }], start).length, 0);
  assert.equal(availableAccounts([{ ...fresh, now: now + 4 * hour }], start).length, 1);
  assert.equal(availableAccounts([{ ...fresh, now: now + 4 * hour }], [{ key: "codex", at: time(-12), cost: 20 }, ...start]).length, 1);
  assert.equal(availableAccounts([{ ...fresh, now: now + hour, renewedAt: now + 1 }], start).length, 1);
  assert.equal(choose([forecast({ ...row, left: 11 }, [done], history, now)], "lead"), undefined);
});

it("a first player uses player time from another plan at the receiving plan's price", () => {
  const local = forecast(row, [done], history, now);
  const other = forecast(
    { ...row, driver: "antigravity", scope: "Claude and GPT" },
    [{ ...done, kind: "player" }],
    history.map((h) => ({ ...h, usedPercent: h.usedPercent * 2 })),
    now,
  );
  fillEstimates([local, other]);
  const quote = choose([local], "player")!.quote;
  assert.equal(quote.count, 0);
  assert.equal(quote.ms, 2 * hour);
  assert.equal(quote.cost.toFixed(2), "2.00");
  assert.equal(other.estimates.player?.cost, 4);
});

it("uses the original seat table without an installed rotation", () => {
  const seats = JSON.parse(readFileSync("tests/seat-models/fixtures/seat-models.json", "utf8"));
  const defaults = seats.lead_rotation;
  delete seats.lead_rotation;
  assert.deepEqual(rotation({ ...seats, lead_rotation: defaults }).map(r => r.name), ["opus", "neon", "astra", "google-opus"]);
  assert.equal(rotation(seats, defaults, "player")[0]!.model, seats.lead.model);
  const fallback = rotation(seats, defaults);
  assert.ok(fallback.some(r => r.name === "google-opus"));
  assert.equal(fallback[0]!.name, "opus");
  assert.equal(fallback.filter(r => r.instanceId === "claudeAgent").length, 1);
  assert.ok(fallback.some((r) => r.instanceId === "codex"));
});
it("the quote reaches the caller and the real workflow log before start, with the same run for later cost", () => {
  const dir = mkdtempSync(join(tmpdir(), "pace-"));
  const old = process.env.XDG_STATE_HOME;
  const file = join(dir, "quote");
  const fd = openSync(file, "w");
  try {
    process.env.XDG_STATE_HOME = dir;
    const log = jobLog(true, "example", Date.now());
    const start = { key: "sample", run: "example", cost: 6, at: time(0), kind: "player", item: "JOB-1", id: "" };
    announce(start, "Player", 2, log, fd);
    assert.match(readFileSync(file, "utf8"), /6.00 weekly points/);
    const rows = () =>
      readFileSync(join(dir, "agent-ops/workflows.jsonl"), "utf8")
        .trim()
        .split("\n")
        .map((line) => JSON.parse(line));
    assert.deepEqual(
      rows().map((r) => [r.outcome, r.cost]),
      [["estimate", 6]],
    );
    log("started", { id: "job" });
    assert.deepEqual(
      rows().map((r) => [r.run, r.outcome]),
      [
        ["example", "estimate"],
        ["example", "started"],
      ],
    );
  } finally {
    closeSync(fd);
    if (old === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = old;
    rmSync(dir, { recursive: true, force: true });
  }
});

it("a small unread chat does not consume the entire week", () => {
  const idle = { ...row, expected: undefined, resetsAt: time(168), left: 100, perHour: 0, mayUsePerHour: 100 / 168 };
  const a = forecast(idle, [done, { ...lead("chat"), kind: "other", start: now, end: null }], history, now + hour / 20);
  assert.ok(a.pending > 0);
  assert.ok(choose([a], "lead"));
});
it("allows a small job in a fresh session before paired readings exist", () => {
  const first = history.map(({ at, account, usedPercent, resetsAt }) => ({ at, account, usedPercent, resetsAt }));
  for (const driver of ["codex", "claudeAgent"]) {
    const fresh = { ...row, driver, perHour: 0, sessionResetsAt: time(5) };
    assert.ok(choose([forecast({ ...fresh, sessionLeft: 100 }, [done], first, now)], "lead"));
    assert.equal(choose([forecast({ ...fresh, sessionLeft: 50 }, [done], first, now)], "lead"), undefined);
  }
});
it("uses the observed Google window ratio before the first paired readings", () => {
  const first = history.map(({ at, account, usedPercent, resetsAt }) => ({ at, account, usedPercent, resetsAt }));
  const google = { ...row, driver: "antigravity", scope: "Claude and GPT", sessionResetsAt: time(4) };
  assert.ok(choose([forecast({ ...google, sessionLeft: 100 }, [done], first, now)], "lead"));
  assert.equal(choose([forecast({ ...google, sessionLeft: 10 }, [done], first, now)], "lead"), undefined);
});
it("a flat meter carries the last minutes into the next increase without locking the account", () => {
  const t = { ...done, id: "late", start: now - hour / 2, end: now - hour / 4 };
  const readings = [...history.slice(0, 2), { ...history[2]!, usedPercent: 39 }];
  const a = forecast(row, [{ ...done, end: now - hour }, t], readings, now);
  assert.ok(a.pending > 0);
  assert.equal(availableAccounts([a], [{ key: a.key, at: time(-0.5), cost: 0.2 }]).length, 1);
  const b = forecast({ ...row, readingAt: time(1) }, [{ ...done, end: now - hour }, t], [...readings, { ...history[2]!, at: time(1) }], now + hour);
  assert.equal(b.jobs.get("late")!.points, 1);
  assert.equal(b.pending, 0);
});
it("counts a running helper after renewal and quotes a player when all player samples expired", () => {
  const a = forecast({ ...row, perHour: null }, [done, { ...lead("helper"), kind: "other", end: null }], history, now);
  assert.ok(a.recent > 0);
  fillEstimates([a]);
  assert.equal(a.estimates.player?.cost, a.estimates.lead?.cost);
});
it("the comparison ignores chat starts and counts a lead crossing plans once", () => {
  const a = forecast(
    row,
    [done, { ...lead("chat"), kind: "other" }, { ...lead("already-open"), created: now - 3 * hour }, { ...lead("delayed"), created: now - 1.5 * hour }],
    history,
    now,
  );
  const b = forecast({ ...row, driver: "claudeAgent" }, [lead("done"), lead("new")], history, now);
  assert.deepEqual(
    comparison([a, b], now - hour, now - 2 * hour, now).map((p) => [p.starts, p.moves]),
    [
      [2, 0],
      [1, 1],
    ],
  );
});

it("the first point after a reset pays for new work and a start keeps its new week's spacing", () => {
  const samples = [
    { ...history[0]!, resetsAt: time(-0.5), usedPercent: 96 },
    { ...history[2]!, usedPercent: 1 },
  ];
  const late = { ...done, start: now - hour / 4 };
  const a = forecast({ ...row, perHour: 0 }, [late], samples, now);
  assert.equal(a.jobs.get("done")!.points, 1);
  assert.equal(availableAccounts([a], [{ key: a.key, cost: 2, at: time(-0.25), resetsAt: time(120) }]).length, 0);
});
it("partial jobs cannot teach the price of a whole lead", () => {
  for (const part of [
    { ...done, priorMs: hour },
    { ...done, created: now - 3 * hour },
  ]) {
    assert.equal(forecast(row, [part], history, now).estimates.lead, null);
  }
});
it("ordinary work can establish a first price without a retained lead or player", () => {
  const a = forecast(row, [{ ...done, kind: "other" }], history, now);
  fillEstimates([a]);
  assert.ok(choose([a], "lead"));
  assert.ok(choose([a], "player"));
});

it("releases a refused request but keeps a reservation after a lost reply", () => {
  for (const stderr of [
    "The server refused the arguments: invalid provider",
    "The server refused the request: invalid project",
    "Model example on provider sample rejected options: invalid",
    "Model example is not advertised by provider sample.",
    "Model example needs provider sample at v2 or newer, version unavailable.",
    'Provider instance "sample" is disabled for project example.',
    "No running T3 Code server uses /example. Start T3 Code, then retry.",
    "Thread example was not found",
    "Thread example is no longer available.",
  ]) {
    assert.ok(refused({ code: 1, stderr, timedOut: false }));
    assert.ok(!refused({ code: 130, stderr, timedOut: false }));
    assert.ok(!refused({ code: 1, stderr, timedOut: true }));
  }
  assert.ok(!refused({ code: 1, stderr: "connection lost", timedOut: false }));
});

it("an early renewal charges the new week's first reading, even with the old deadline still ahead", () => {
  const next = time(168 - 0.5);
  const a = forecast(
    { ...row, resetsAt: next, expected: undefined, perHour: 0 },
    [{ ...done, start: now - hour / 4 }],
    [
      { ...history[0]!, usedPercent: 95, resetsAt: time(24) },
      { ...history[2]!, usedPercent: 1, resetsAt: next },
    ],
    now,
  );
  assert.equal(a.jobs.get("done")!.points, 1);
  assert.equal(availableAccounts([a], [{ key: a.key, at: time(-0.25), cost: 2, resetsAt: time(24) }]).length, 0);
});

it("renewal between the first turn and confirmation clears only the old week's spacing", () => {
  const start = { id: "done", key: "codex", at: time(-0.49), resetsAt: time(-0.5), cost: 2 };
  for (const offset of [-0.51, -0.48]) {
    const a = forecast({ ...row, resetsAt: time(167.5), expected: undefined, perHour: 0 }, [{ ...done, start: now + offset * hour }], history, now);
    assert.equal(availableAccounts([a], [start]).length, offset < -0.5 ? 1 : 0);
  }
});

it("a meter refill with the same deadline clears only starts known to precede it", () => {
  const samples = [41.93, 0.36, 0.5].map((usedPercent, i) => ({ ...history[i]!, usedPercent }));
  const a = forecast({ ...row, perHour: 0, mayUsePerHour: 0.5 }, [], samples, now);
  const start = { key: a.key, cost: 2, resetsAt: row.resetsAt };
  assert.equal(availableAccounts([a], [{ ...start, at: time(-2.1) }]).length, 1);
  assert.equal(availableAccounts([a], [{ ...start, at: time(-1.5) }]).length, 0);
  assert.equal(availableAccounts([a], [{ ...start, at: time(-0.5) }]).length, 0);
});

it("an unfinished lead still needs room between turns until it settles", () => {
  const tight = { ...row, expected: undefined, left: 3, perHour: 0 };
  const waiting = { ...lead("waiting"), end: now - hour / 16 };
  const a = forecast(tight, [done, waiting], history, now);
  assert.ok(a.pending > 0);
  assert.equal(choose([a], "lead"), undefined);
  assert.equal(forecast(tight, [done, { ...waiting, finished: true }], history, now).pending, 0);
});

it("a long pause reserves multiple turns only up to each renewal", () => {
  const samples = [-5, -4, -3, -2, -1, 0].map(n => ({ ...history[0]!, at: time(n), usedPercent: 40+n }));
  const jobs = [
    { ...done, id: "short", start: now - 5 * hour, end: now - 4 * hour },
    { ...done, id: "long", start: now - 4 * hour, end: now },
    { ...lead("waiting"), start: now - 4 * hour, end: now - hour },
  ];
  const a = forecast(row, jobs, samples, now);
  assert.equal(a.estimates.lead!.ms, 2.5 * hour);
  assert.equal(a.pending, 2.5 * hour * a.price);
  const soon = forecast({ ...row, expected: undefined, resetsAt: time(1) }, jobs, samples, now);
  assert.equal(soon.pending, 0.75 * hour * a.price);
  const short = forecast({ ...row, driver: "antigravity", perHour: 0, sessionLeft: 8, sessionResetsAt: time(1) }, jobs, samples, now);
  assert.ok(short.room(1) > 0);
  assert.ok(short.room(1.5) < 0);
  const oldest = { ...jobs[2]!, start: now - 6 * hour };
  const beyond = forecast(row, [...jobs.slice(0, 2), oldest], samples, now);
  assert.equal(beyond.pending, 2.5 * hour * beyond.price);
  assert.equal(forecast(row, [...jobs.slice(0, 2), { ...jobs[2]!, movedAway: true }], samples, now).pending, 0);
});

it("matching reviewer names cannot transfer eligibility across Google plans", () => {
  const seats = JSON.parse(readFileSync("tests/seat-models/fixtures/seat-models.json", "utf8"));
  const defaults = seats.lead_rotation;
  delete seats.lead_rotation;
  const google = defaults.find((r: { name: string }) => r.name === "google-opus");
  seats.reviewers = [{ ...google, name: "neon" }];
  const entries = rotation(seats, defaults);
  const statuses = entries.map(r => ({ ...r, eligible: r.model.startsWith("gemini-") }));
  const named = entries.filter(r => r.name === "neon");
  assert.equal(named.length, 2);
  const waiting = statuses.map(m => ({ ...m, eligible: false, reason: m.eligible ? "pending next reading" : "no weekly reading" }));
  assert.equal(modelStatus(named.find(r => r.model.startsWith("gemini-"))!, waiting)?.reason, "pending next reading");
  assert.deepEqual(eligibleModels(entries, statuses).map(r => r.model), [statuses.find(r => r.eligible)!.model]);
});

it("all eligible accounts remain available regardless of legacy hard-build tags", () => {
  const seats = JSON.parse(readFileSync("tests/seat-models/fixtures/seat-models.json", "utf8"));
  const defaults = seats.lead_rotation;
  delete seats.lead_rotation;
  seats.lead = defaults.find((r: { name: string }) => r.name === "google-opus");
  const entries = rotation(seats, defaults);
  const statuses = entries.map(r => ({ ...r, eligible: true }));
  assert.deepEqual(eligibleModels(entries, statuses), entries);
});

it("a full Google session with no deadline budgets five hours and spaces a finished player at measured cost", () => {
  const google = { ...row, driver: "antigravity", scope: "Claude and GPT", expected: undefined,
    left: 21, resetsAt: time(32), perHour: 0, mayUsePerHour: 0.65, sessionLeft: 100, sessionResetsAt: null };
  const a = forecast(google, [done], history, now);
  assert.equal(a.expires, now + 5 * hour);
  assert.ok(a.room(18.09) > 0);
  assert.ok(a.room(20.5) < 0);
  assert.ok(forecast({ ...google, sessionLeft: null }, [done], history, now).room(20.5) > 0);
  assert.ok(a.room(21.01) < 0);
  assert.ok(forecast({ ...google, sessionLeft: 99 }, [done], history, now).room(1) < 0);
  const charge = { points: 2, through: now, partial: false };
  const start = { key: a.key, at: time(-3.4), cost: 3.76, reported: true, totals: { [a.key]: charge } };
  assert.equal(availableAccounts([a], [start]).length, 1);
  assert.equal(availableAccounts([a], [{ ...start, reported: false }]).length, 0);
  charge.partial = true;
  assert.equal(availableAccounts([a], [start]).length, 0);
});

it("budgets the lead and its reviews together on the accounts that would read it", async () => {
  const { reviewPlan } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const meters = ["codex", "claudeAgent", "antigravity"].map(driver =>
    forecast({ ...row, driver, left: driver === "claudeAgent" ? 10.1 : 60 }, [done], history, now));
  const plan = reviewPlan(meters, "any-two", "codex", { leadCost: 2 });
  assert.deepEqual(plan?.accounts.sort(), ["antigravity", "codex"]);
  assert.equal(reviewPlan(meters, "any-two", "codex", { leadCost: 49.9 }), null);
  meters[2]!.setReviewHold(50);
  assert.equal(reviewPlan(meters, "any-two", "codex", { leadCost: 2 }), null);
  const writer = meters[0]!;
  const launch = () => choose([writer], "lead", new Map([[writer, reviewPlan(meters, "any-two", "codex", { leadCost: 2 })]]));
  assert.equal(launch(), undefined);
  meters[1] = forecast({ ...row, driver: "claudeAgent" }, [done], history, now);
  assert.deepEqual(reviewPlan(meters, "any-two", "codex", { leadCost: 2 })?.accounts, ["codex", "claudeAgent"]);
  assert.equal(launch()?.key, "codex");
});

it("a review keeps its families until exhaustion and cannot count a writer twice", async () => {
  const { reviewPlan } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const meters = ["codex", "claudeAgent", "antigravity"].map(driver =>
    forecast({ ...row, driver }, [done], history, now));
  const prior = ["codex", "claudeAgent"];
  assert.equal(reviewPlan(meters, "any-two", "codex")?.accounts.length, 3);
  assert.deepEqual(reviewPlan(meters, "any-two", "codex", { prior })?.accounts, prior);
  assert.deepEqual(reviewPlan(meters.slice(1), "any-two", "codex", { prior })?.accounts.sort(), ["antigravity", "claudeAgent"]);
  assert.equal(reviewPlan([meters[0]!, meters[0]!], "any-two", "codex"), null);
});

it("replaces a reservation with measured reviewer work once, then releases it on settlement", async () => {
  const { reserveReviews } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const meter = forecast(row, [{ ...done, kind: "other", id: "reader", turnId: "reader" }], history, now);
  const start = { id: "author", reviews: ["codex", "antigravity"] };
  const rooms = [meter, forecast({ ...row, driver: "antigravity" }, [done], history, now)];
  const cost = reserveReviews(rooms, [start], () => ["reader", "reader"]);
  assert.equal(cost.codex, 0);
  assert.equal(cost.antigravity, 0.15);
  assert.equal(reserveReviews(rooms, [{ ...start, reported: true }], () => []).antigravity ?? 0, 0);
  assert.equal(reserveReviews(rooms, [start], () => []).codex, 0.18);
});

it("protects standing work on a quiet writer when two other accounts review", async () => {
  const { reviewPlan } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const pair = ["codex", "antigravity"].map(driver => forecast({ ...row, driver }, [], history, now));
  for (const left of [15, 17]) {
    const writer = forecast({ ...row, driver: "claudeAgent", left, perHour: 0, expected: { resetsAt: time(4), keep: 10 } },
      [done, { ...done, id: "main", standing: true, kind: "other" }],
      history.map((r, i) => ({ ...r, usedPercent: 100 - left - 4 + 2 * i })), now);
    const leadCost = writer.estimates.lead!.cost;
    assert.equal(leadCost, 2);
    assert.equal(writer.reviewBudget(leadCost).spare, left - 16);
    const plan = reviewPlan(pair, "any-two", writer.key, { leadCost });
    assert.deepEqual(plan?.accounts, ["codex", "antigravity"]);
    const expected = left === 15 ? undefined : writer.key;
    assert.equal(choose([writer], "lead", new Map([[writer, plan]]))?.key, expected);
    fillEstimates([writer]);
    assert.equal(choose([writer], "player", new Map([[writer, undefined]]))?.key, expected);
  }
});

it("keeps standing work funded when a test player starts with no review plan", () => {
  const turns: Turn[] = [
    { ...done, kind: "other", standing: true, end: now - hour },
    { ...done, id: "player", kind: "player", start: now - hour },
  ];
  for (const left of [5, 6]) {
    const samples = history.map((r, i) => ({ ...r, usedPercent: 100 - left - [0.742, 0.11, 0][i]!, resetsAt: time(15.7) }));
    const meter = forecast({ ...row, driver: "claudeAgent", expected: undefined, resetsAt: time(15.7),
      left, perHour: 0, sessionLeft: 100, sessionResetsAt: time(5) }, turns, samples, now);
    assert.ok(Math.abs(meter.estimates.player!.cost - 0.11) < 1e-8);
    assert.ok(Math.abs(meter.reviewBudget(0).standing - 0.316) < 1e-8);
    assert.equal(choose([meter], "player")?.key, left === 5 ? undefined : meter.key);
  }
});

it("keeps the funded pair at the December 27 burn rates for launches and reviews", async () => {
  const { reviewPlan } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const sample = [
    { key: "codex", standing: 0, margin: 3.057, recent: 7.99 },
    { key: "antigravity", standing: 0, margin: 0.447, recent: 1.71 },
    { key: "claudeAgent", standing: 0.316, margin: 0.115, recent: 0.67 },
  ];
  const meters = sample.map(({ key, standing, margin, recent }) => ({
    ...forecast({ ...row, driver: key, perHour: recent }, [], history, now),
    reviewBudget: () => ({ standing, margin, spare: 1 }),
  }));
  const options = { changesPerHour: 125 / 48 };
  const pair = ["codex", "antigravity"];
  for (const leadCost of [0, 1]) {
    const plan = reviewPlan(meters, "any-two", "codex", { ...options, leadCost });
    assert.deepEqual(plan?.accounts, pair);
    assert.deepEqual(plan?.budgets.map(b => b.sustainable), [false, false, false]);
  }
  assert.deepEqual(reviewPlan(meters, "any-two", "codex", { ...options, prior: pair })?.accounts, pair);
  meters[0]!.measuredRate = 20;
  meters[1]!.measuredRate = 0.4;
  assert.deepEqual(reviewPlan(meters, "any-two", "codex", options)?.accounts, pair);
  assert.deepEqual(reviewPlan(meters.slice(1), "any-two", "", options)?.accounts, ["antigravity", "claudeAgent"]);
});

it("counts recent use once and lets a third reader join only at a sustainable pace", async () => {
  const { reviewPlan } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const readers = (rate: number) => ["codex", "antigravity", "claudeAgent"].map(driver =>
    forecast({ ...row, driver, perHour: driver === "claudeAgent" ? rate : 0.2 }, [], history, now));
  const pick = (rate: number) => reviewPlan(readers(rate), "any-two", "", { changesPerHour: 2 })?.accounts;
  assert.deepEqual(pick(2.5), ["codex", "antigravity", "claudeAgent"]);
  assert.deepEqual(pick(3), ["codex", "antigravity"]);
  assert.deepEqual(pick(4), ["codex", "antigravity"]);
  assert.deepEqual(reviewPlan(readers(4), "three", "")?.accounts, ["codex", "antigravity", "claudeAgent"]);
});

it("refuses an unsustainable reviewer family when another sustainable pair fits (AGENT-737)", async () => {
  const { reviewPlan } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  // 20 pts left for 10 hours -> 2.0 raw pts/h, 1.8 pts/h with 10% review reserve.
  // Codex at 1.9 pts/h is over the 90% turn pace -> sustainable: false and must be skipped when antigravity + claudeAgent fit sustainably.
  const tenHours = new Date(now + 10 * hour).toISOString();
  const meters = [
    forecast({ ...row, driver: "codex", left: 20, resetsAt: tenHours, perHour: 1.9 }, [], history, now),
    forecast({ ...row, driver: "antigravity", left: 20, resetsAt: tenHours, perHour: 0.5 }, [], history, now),
    forecast({ ...row, driver: "claudeAgent", left: 20, resetsAt: tenHours, perHour: 0.4 }, [], history, now),
  ];
  const plan = reviewPlan(meters, "any-two", "");
  assert.deepEqual(plan?.accounts, ["antigravity", "claudeAgent"]);
  assert.equal(plan?.budgets.find(b => b.key === "codex")?.sustainable, false);
  // Prior panel carrying unsustainable codex still drops codex when a sustainable pair fits.
  assert.deepEqual(reviewPlan(meters, "any-two", "", { prior: ["codex", "antigravity"] })?.accounts, ["antigravity", "claudeAgent"]);
  // Burst of 4 points in the first 30m of a 2h window followed by 90m idle (perHour = 0),
  // even with an older 8-hour job 4 days ago diluting the weekly average price: 2h meter burn = 2.0 pts/h > 1.8 -> codex skipped.
  const burstHistory = [
    { at: new Date(now - 96 * hour).toISOString(), account: "k", usedPercent: 68, resetsAt: tenHours },
    { at: new Date(now - 88 * hour).toISOString(), account: "k", usedPercent: 76, resetsAt: tenHours },
    { at: new Date(now - 2 * hour).toISOString(), account: "k", usedPercent: 76, resetsAt: tenHours },
    { at: new Date(now - 1.5 * hour).toISOString(), account: "k", usedPercent: 80, resetsAt: tenHours },
    { at: new Date(now).toISOString(), account: "k", usedPercent: 80, resetsAt: tenHours },
  ];
  const oldSlowTurn = { id: "old", kind: "lead" as const, start: now - 96 * hour, end: now - 88 * hour, finished: true };
  const burstTurn = { id: "burst", kind: "lead" as const, start: now - 2 * hour, end: now - 1.5 * hour, finished: true };
  const burstMeters = [
    forecast({ ...row, driver: "codex", left: 20, resetsAt: tenHours, perHour: 0 }, [oldSlowTurn, burstTurn], burstHistory, now),
    forecast({ ...row, driver: "antigravity", left: 20, resetsAt: tenHours, perHour: 0.5 }, [], history, now),
    forecast({ ...row, driver: "claudeAgent", left: 20, resetsAt: tenHours, perHour: 0.4 }, [], history, now),
  ];
  assert.equal(reviewPlan(burstMeters, "any-two", "")?.budgets.find(b => b.key === "codex")?.sustainable, false);
  assert.deepEqual(reviewPlan(burstMeters, "any-two", "")?.accounts, ["antigravity", "claudeAgent"]);
  // 3-day reflected-interval ratio check: 8h=8pts 4 days ago, 1h=8pts 36h ago (with 10m reset shift),
  // 1h=1pt in last 2h -> 3d price = 9/2 = 4.5 pts/h, 2h burn = 2.25 pts/h > 1.8 -> codex skipped.
  const tenHoursShifted = new Date(now + 10 * hour + 10 * 60_000).toISOString();
  const ratioHistory = [
    { at: new Date(now - 96 * hour).toISOString(), account: "k", usedPercent: 63, resetsAt: tenHours },
    { at: new Date(now - 88 * hour).toISOString(), account: "k", usedPercent: 71, resetsAt: tenHours },
    { at: new Date(now - 37 * hour).toISOString(), account: "k", usedPercent: 71, resetsAt: tenHours },
    { at: new Date(now - 36 * hour).toISOString(), account: "k", usedPercent: 71, resetsAt: tenHours },
    { at: new Date(now - 36 * hour + 10 * 60_000).toISOString(), account: "k", usedPercent: 79, resetsAt: tenHoursShifted },
    { at: new Date(now - 2 * hour).toISOString(), account: "k", usedPercent: 79, resetsAt: tenHoursShifted },
    { at: new Date(now - 1 * hour).toISOString(), account: "k", usedPercent: 80, resetsAt: tenHoursShifted },
    { at: new Date(now).toISOString(), account: "k", usedPercent: 80, resetsAt: tenHoursShifted },
  ];
  const ratioTurns = [
    { id: "old4d", kind: "lead" as const, start: now - 96 * hour, end: now - 88 * hour, finished: true },
    { id: "yest36h", kind: "lead" as const, start: now - 37 * hour, end: now - 36 * hour, finished: true },
    { id: "recent1h", kind: "lead" as const, start: now - 2 * hour, end: now - 1 * hour, finished: true },
  ];
  const ratioMeters = [
    forecast({ ...row, driver: "codex", left: 20, resetsAt: tenHoursShifted, perHour: 0.5 }, ratioTurns, ratioHistory, now),
    forecast({ ...row, driver: "antigravity", left: 20, resetsAt: tenHoursShifted, perHour: 0.5 }, [], history, now),
    forecast({ ...row, driver: "claudeAgent", left: 20, resetsAt: tenHoursShifted, perHour: 0.4 }, [], history, now),
  ];
  assert.equal(reviewPlan(ratioMeters, "any-two", "")?.budgets.find(b => b.key === "codex")?.sustainable, false);
  assert.deepEqual(reviewPlan(ratioMeters, "any-two", "")?.accounts, ["antigravity", "claudeAgent"]);
  // Saved balance check: if saved history still shows 100% used while a fresh unpersisted refill arrived,
  // pace-check still holds the plan, so reviewPlan skips codex when two healthy alternatives fit.
  const savedExhausted = [
    { at: new Date(now - 3 * hour).toISOString(), account: "k", usedPercent: 100, resetsAt: tenHours },
  ];
  const freshRefill = [
    ...savedExhausted,
    { at: new Date(now).toISOString(), account: "k", usedPercent: 0, resetsAt: new Date(now + 168 * hour).toISOString() },
  ];
  const refillMeters = [
    forecast({ ...row, driver: "codex", left: 100, resetsAt: new Date(now + 168 * hour).toISOString(), perHour: 0 }, [], freshRefill, now, savedExhausted),
    forecast({ ...row, driver: "antigravity", left: 20, resetsAt: tenHours, perHour: 0.5 }, [], history, now, history),
    forecast({ ...row, driver: "claudeAgent", left: 20, resetsAt: tenHours, perHour: 0.4 }, [], history, now, history),
  ];
  assert.equal(reviewPlan(refillMeters, "any-two", "")?.budgets.find(b => b.key === "codex")?.sustainable, false);
  assert.deepEqual(reviewPlan(refillMeters, "any-two", "")?.accounts, ["antigravity", "claudeAgent"]);
  // Announced reset + reserve on saved balance: 30 left with 10-pt reserve, announced reset in 10h vs provider 100h ->
  // savedAllowed = (20 * 0.9) / 10 = 1.8 pts/h, so 1.0 pts/h stays sustainable (does not disqualify healthy reviewer).
  const hundredHours = new Date(now + 100 * hour).toISOString();
  const announcedHistory = [
    { at: new Date(now - 2 * hour).toISOString(), account: "k", usedPercent: 68, resetsAt: hundredHours },
    { at: new Date(now).toISOString(), account: "k", usedPercent: 70, resetsAt: hundredHours },
  ];
  const announcedTurn = { id: "ann", kind: "lead" as const, start: now - 2 * hour, end: now, finished: true };
  const announcedMeters = [
    forecast({ ...row, driver: "codex", left: 20, resetsAt: tenHours, perHour: 1.9 }, [], history, now, history),
    forecast({ ...row, driver: "antigravity", left: 30, resetsAt: hundredHours, perHour: 1.0, expected: { resetsAt: tenHours, keep: 10 } }, [announcedTurn], announcedHistory, now, announcedHistory),
    forecast({ ...row, driver: "claudeAgent", left: 20, resetsAt: tenHours, perHour: 0.4 }, [], history, now, history),
  ];
  assert.equal(reviewPlan(announcedMeters, "any-two", "")?.budgets.find(b => b.key === "antigravity")?.sustainable, true);
  assert.deepEqual(reviewPlan(announcedMeters, "any-two", "")?.accounts, ["antigravity", "claudeAgent"]);
});

it("keeps Codex through a planned burn and budgets standing work through renewal", async () => {
  const { reviewPlan } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const meters = ["claudeAgent", "antigravity", "codex"].map(driver =>
    forecast({ ...row, driver, perHour: driver === "codex" ? 10 : 0,
      left: driver === "claudeAgent" ? 26.8 : 60 },
      [{ ...done, kind: "other", standing: driver === "claudeAgent" }], history, now));
  const plan = reviewPlan(meters, "any-two", "antigravity", { changesPerHour: 2 });
  assert.deepEqual(plan?.accounts, ["codex", "antigravity"]);
  assert.ok(Math.abs(plan!.budgets.find(b => b.key === "claudeAgent")!.margin - 0.05) < 0.001);
  assert.deepEqual(reviewPlan(meters.slice(0, 2), "any-two", "antigravity")?.accounts, ["antigravity", "claudeAgent"]);
  meters[2]!.setReviewHold(50);
  assert.equal(reviewPlan(meters, "any-two", "antigravity", { leadCost: 1 })?.accounts.includes("codex"), false);
});

it("reserves the ongoing Homelab lead but not a one-off task about it", async () => {
  const { standingThread } = await import("../../dot_local/share/steward-checks/job-records.ts");
  for (const title of ["Main", "Coordinator", "Homelab", "Homelab Lead: ongoing work"]) assert.ok(standingThread(title));
  assert.equal(standingThread("Homelab: one repair"), false);
});

it("replaces an unaffordable prior reviewer and waits if no replacement fits", async () => {
  const { reviewPlan } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const meters = ["codex", "antigravity", "claudeAgent"].map(driver =>
    forecast({ ...row, driver }, [], history, now));
  const prior = ["codex", "antigravity"];
  assert.equal(reviewPlan(meters, "three", "", { prior })?.accounts.length, 3);
  meters[1]!.setReviewHold(50);
  assert.deepEqual(reviewPlan(meters, "any-two", "", { prior })?.accounts, ["codex", "claudeAgent"]);
  assert.equal(reviewPlan(meters, "three", ""), null);
  assert.equal(reviewPlan(meters.slice(0, 2), "any-two", ""), null);
});

it("reserves ongoing work after its average duration even for reviews", () => {
  const active = { ...lead("long"), start: now - 3 * hour, end: null };
  const meter = forecast(row, [done, active], history, now);
  assert.ok(meter.reviewBudget(0).margin < forecast(row, [done], history, now).reviewBudget(0).margin);
});

it("only this review's turns spend its hold when a finder resumes the same chat", async () => {
  const { reserveReviews } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const older = { ...done, kind: "other" as const, id: "chat", turnId: "old" };
  const latest = { ...older, turnId: "repair", start: now - hour / 100 };
  const m = forecast(row, [older, latest], history, now);
  const cost = reserveReviews([m], [{ id: "run", reviews: ["codex"] }], () => ["repair"]);
  assert.ok(cost.codex! > 0.16 && cost.codex! < 0.18);
  assert.equal(reserveReviews([m], [{ id: "run", reviews: ["codex"] }], () => ["old"]).codex, 0);
});

it("a lead crossing the average keeps a bounded reserve for its review and the next launch", async () => {
  const { reviewPlan } = await import("../../dot_local/share/steward-checks/job-pace.ts");
  const weekly = { ...row, expected: undefined };
  const other = forecast({ ...weekly, driver: "antigravity" }, [], history, now);
  for (const offset of [0, -1, 1, hour]) {
    const active = { ...lead("writer"), start: now - 2 * hour - offset, end: null };
    const meter = forecast(weekly, [done, active], history, now);
    const held = weekly.left! - meter.reviewBudget(0).spare;
    assert.ok(held > 0 && held <= meter.estimates.lead!.ms * meter.price + 1e-8, String(held));
    for (const leadCost of [0, 1])
      assert.deepEqual(reviewPlan([meter, other], "any-two", "codex", { leadCost })?.accounts, ["codex", "antigravity"]);
    const short = forecast({ ...weekly, sessionLeft: 20, sessionResetsAt: time(0.5) }, [done, active], history, now);
    assert.ok(Math.abs(short.reviewBudget(0).spare - (4 - short.price * hour / 2)) < 1e-8);
  }
});
