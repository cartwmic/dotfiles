import { firstInput, repeatShare, reviewCost } from "../../dot_local/share/steward-checks/job-records.ts";
import { announce, jobLog, rotation, eligibleModels, refused } from "../../dot_local/share/steward-checks/job-dispatch.ts";
import { mkdirSync, writeFileSync, utimesSync } from "node:fs";
import { readFileSync, mkdtempSync, rmSync, openSync, closeSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import assert from "node:assert/strict";
import { it } from "node:test";
import {
  nextMove,
  measuredTurn,
  assessHandoff,
  account,
  choose,
  forecast,
  pool,
  availableAccounts,
  fillEstimates,
  nextSlot,
  comparison,
} from "../../dot_local/share/steward-checks/job-pace.ts";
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
const done: Turn = { id: "done", start: now - 2 * hour, end: now, kind: "lead", movable: false, finished: true, history: 10000 };
const lead = (id: string): Turn => ({ ...done, id, start: now - hour / 8, end: now, history: 100, finished: false, movable: true });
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
  const fallback = rotation(seats, defaults);
  assert.ok(fallback.some(r => r.name === "google-opus"));
  assert.equal(fallback[0]!.model, seats.lead.model);
  assert.ok(fallback.some((r) => r.tags?.includes("hard-build")));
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

it("out of twelve idle leads only the best net relief moves, never one running or almost done", () => {
  const group = Array.from({ length: 12 }, (_, i) => ({ ...lead(String(i)), history: 500 - i }));
  const target = forecast(row, [done], history, now);
  function move(turns: Turn[]) {
    return nextMove([forecast({ ...row, driver: "claudeAgent", perHour: 5 }, [done, ...turns], history, now), target]);
  }
  assert.equal(move(group)?.id, "11");
  assert.equal(
    move([
      { ...lead("running"), end: null },
      { ...lead("finishing"), start: now - 1.9 * hour },
    ]),
    undefined,
  );
  assert.equal(move([{ ...lead("moved"), priorMs: hour * 1.85 }]), undefined);
  assert.equal(move([{ ...lead("costly"), history: 1e6 }]), undefined);
});

it("a move waits for both meters and stops on costly repeated work or missing cache data", () => {
  const src = forecast({ ...row, driver: "claudeAgent", perHour: 6 }, [done, lead("moving")], history, now);
  const dest = forecast(row, [done], history, now);
  const choice = nextMove([src, dest]);
  assert.ok(choice);
  const move = { ...choice, at: time(-0.09) };
  assert.equal(measuredTurn(move, src, dest), undefined);
  const turn = { ...lead("moving"), start: now - hour * 0.08, end: now - hour * 0.02 };
  const after = forecast(row, [done, turn], history, now);
  assert.equal(measuredTurn(move, { ...src, at: turn.end }, after), undefined);
  assert.equal(measuredTurn(move, src, { ...after, at: turn.end }), undefined);
  const ms = measuredTurn(move, src, after);
  assert.equal(ms, 0.06 * hour);
  const finished = forecast(row, [done, { ...turn, finished: true }], history, now);
  const costly = assessHandoff(move, src, finished, ms, 400, 1)!;
  assert.equal(costly.reloaded, 100);
  assert.match(costly.stopped!, /repeating work/);
  assert.match(assessHandoff(move, src, after, ms, undefined, 0)!.stopped!, /missing cache/);
  assert.equal(assessHandoff(move, src, after, ms, 0, 0), undefined);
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
  assert.equal(entries.filter(r => r.name === "neon").length, 2);
  assert.deepEqual(eligibleModels(entries, statuses, false).map(r => r.model), [statuses.find(r => r.eligible)!.model]);
});

it("both Opus accounts can take hard builds without an explicit rotation", () => {
  const seats = JSON.parse(readFileSync("tests/seat-models/fixtures/seat-models.json", "utf8"));
  const defaults = seats.lead_rotation;
  delete seats.lead_rotation;
  seats.lead = defaults.find((r: { name: string }) => r.name === "google-opus");
  const entries = rotation(seats, defaults);
  const statuses = entries.map(r => ({ ...r, eligible: r.instanceId === "claudeAgent" }));
  assert.deepEqual(eligibleModels(entries, statuses, true).map(r => r.name), ["opus"]);
});

it("measures all receiving turns and discounts the lead's ordinary repetition", () => {
  const src = forecast({ ...row, driver: "claudeAgent", perHour: 6 }, [done, lead("moving")], history, now);
  const dest = forecast(row, [done], history, now);
  const choice = nextMove([src, dest])!;
  const turn = { ...lead("moving"), start: now - hour * 0.08, end: now - hour * 0.02 };
  const after = forecast(row, [done, turn, { ...turn, start: now - hour * 0.02, end: now - 1 }], history, now);
  assert.equal(measuredTurn({ ...choice, at: time(-0.09) }, src, after), hour * 0.08 - 1);
  const rows = ["status", "status", "status", "new"].map((cmd, i) => ({ cmd, updated_at: time(i - 2) }));
  assert.equal(repeatShare(rows, time(0)).fraction, 0);
});

it("a short turn cannot cap a costly reload on a cheaper destination", () => {
  const src = forecast({ ...row, driver: "claudeAgent", perHour: 6 }, [done, lead("moving")], history, now);
  const dest = forecast(row, [done], history, now);
  const move = { ...nextMove([src, dest])!, at: time(-0.1) };
  const unfinished = forecast(row, [done, lead("moving")], history, now);
  assert.equal(assessHandoff(move, src, unfinished, 1000, move.history, 0), undefined);
  const finished = forecast(row, [done, { ...lead("moving"), finished: true }], history, now);
  const result = assessHandoff(move, src, { ...finished, rate: dest.rate * 2 }, 1000, move.history, 1)!;
  assert.ok(result.loss! > result.spent);
  assert.ok(result.stopped);
});

it("recognizes the same work and review through a login shell", () => {
  const commands = ["git status", "change review 42", "/usr/bin/zsh -lc 'git status'", "/bin/bash -lc 'nice -n 15 change review 42'"];
  const repeated = repeatShare(commands.map((cmd, i) => ({ cmd, updated_at: time(i-2) })), time(0));
  assert.equal(repeated.work, 1);
  assert.equal(repeated.fraction, 1);
});

it("a cheap redo is not useful work spared, and a flat meter cannot settle it", () => {
  const src = forecast({ ...row, driver: "claudeAgent", perHour: 6 }, [done, lead("moving")], history, now);
  const dest = forecast(row, [done], history, now);
  const move = { ...nextMove([src, dest])!, at: time(-0.2) };
  const after = forecast(row, [done, { ...lead("moving"), finished: true }], history, now);
  const redo = assessHandoff(move, { ...src, price: 10 * src.price }, after, hour / 8, 0, 1)!;
  assert.equal(redo.saved, 0);
  assert.ok(redo.stopped);
  assert.ok(assessHandoff(move, src, after, hour / 8, 0, 0, 1)!.stopped);
  assert.equal(assessHandoff(move, src, { ...after, reflectedAt: now-hour }, hour / 8, 10, 0), undefined);
});

it("a tiny final check does not hide earlier work, and either depleted window warrants relief", () => {
  const dest = forecast(row, [done], history, now);
  const busy = { ...row, driver: "claudeAgent" };
  const last = { ...lead("tiny"), start: now-10000 };
  const first = { ...last, start: now-2*hour+60000, end: last.start };
  assert.equal(nextMove([forecast({...busy, perHour: 5}, [done, first, last], history, now), dest]), undefined);
  for (const source of [{...busy, left: 0}, {...busy, sessionLeft: 1, sessionResetsAt: time(4)}]) {
    assert.ok(nextMove([forecast(source, [done, lead("eligible")], history, now), dest]));
  }
});

it("uses the earliest receiving request in the same Google conversation after the usage scan catches up", async () => {
  const home = mkdtempSync(join(tmpdir(), "usage-"));
  const db = { prepare: () => ({ get: () => ({ driver: "antigravity", native: "same" }) }) } as unknown as Parameters<typeof firstInput>[1];
  try {
    const dir = join(home, ".t3/userdata");
    mkdirSync(dir, { recursive: true });
    const file = join(dir, "usage-antigravity-cache-v1.json");
    const rows = [[now-1,0,0,8,9,0], [now+4,0,0,1,2,0], [now+1,0,0,3,4,0]];
    writeFileSync(file, JSON.stringify({ "/same.db": {c:rows}, "/other.db": {c:[[now,0,0,7,8,0]]} }));
    assert.deepEqual(await firstInput(home, db, "lead", now), {uncached:3, cached:4});
    assert.equal(await firstInput(home, db, "lead", now+5), undefined);
    utimesSync(file, new Date(now-10), new Date(now-10));
    assert.equal(await firstInput(home, db, "lead", now, now+6), "pending");
  } finally {
    rmSync(home, {recursive:true, force:true});
  }
});

it("recognizes a definite background job refusal", () => {
  assert.ok(refused({code:1, timedOut:false, stderr:"The current session is still running background agents or commands."}));
});

it("compares the actual shell argument including escaped and adjacent quotes", () => {
  const plain = "echo 'x' \"$HOME\" " + String.fromCharCode(96) + "pwd" + String.fromCharCode(96) + " a\\b";
  const wrapped = '/usr/bin/zsh -lc "' + plain.replace(/["$\\\x60]/g, c => "\\" + c) + '"';
  const mixed = "/bin/bash -lc 'echo '" + "\"'x'\"" + "' end'";
  const commands = [plain, "echo 'x' end", wrapped, mixed];
  const counts = repeatShare(commands.map((cmd, i) => ({cmd, updated_at: time(i-2)})), time(0));
  assert.equal(counts.work, 2);
});

it("extra wake-ups cannot make the same history cheaper than the remaining job", () => {
  const many = Array.from({length:40}, (_,i) => ({
    ...lead("almost"), history:500, start:now-(40-i)*174000, end:now-(39-i)*174000,
  }));
  const src = forecast({...row, driver:"claudeAgent", perHour:6}, [done,...many], history, now);
  const dest = forecast(row, many.map(t => ({...t,id:"done",history:10000,finished:true})), history, now);
  assert.equal(nextMove([src,dest]), undefined);
  const tiny = many.map(t => ({...t,history:1}));
  assert.equal(nextMove([forecast({...row,driver:"claudeAgent",perHour:6},[done,...tiny],history,now),dest]), undefined);
  const early = forecast({...row,driver:"claudeAgent",perHour:6}, [done,{...lead("early"),history:9900}],history,now);
  assert.equal(nextMove([early,dest]), undefined);
});

it("keeps the limiting window and accounts for work spanning a reset", () => {
  const src = forecast({...row,driver:"claudeAgent",perHour:6}, [done,lead("moving")],history,now);
  const dest = forecast(row,[done],history,now);
  const choice = nextMove([{...src,moveRate:0.1},{...dest,rate:0.2,moveRate:0.2}]);
  assert.ok(choice);
  const move = {...choice, at:time(-0.2), reload:0.8};
  const after = forecast(row,[done,{...lead("moving"),finished:true}],history,now);
  const assess = () => assessHandoff(move,{...src,price:2/hour,rate:0.6},{...after,rate:0.2},hour,move.history,0)!;
  assert.equal(assess().stopped, undefined);
  after.jobs.get("moving")!.partial = true;
  assert.equal(assess().stopped, undefined);
});

it("does not credit a repeated test because unrelated status checks were common", () => {
  const rows = ["status", "status", "test", "test"].map((cmd, i) => ({cmd, updated_at: time(i-3)}));
  assert.equal(repeatShare(rows, time(0)).fraction, 1);
});

it("omits reload samples predating the history or split across providers", () => {
  const source = forecast({...row,driver:"claudeAgent",perHour:6},[done,lead("moving")],history,now);
  for (const invalid of [{priorMs:1000},{created:now-3*hour}]) {
    const dest = forecast(row,[{...done,...invalid}],history,now);
    fillEstimates([source,dest]);
    assert.equal(nextMove([source,dest]), undefined);
  }
});

it("accounts for reserved work before deciding whether the source needs relief", () => {
  const src = forecast({...row,driver:"claudeAgent",sessionLeft:5,sessionResetsAt:time(1),perHour:0.5},
    [done,lead("moving"),{...lead("working"),end:null}],history,now);
  assert.ok(nextMove([src,forecast(row,[done],history,now)]));
});

it("does not borrow input usage from the next receiving turn", async () => {
  const home = mkdtempSync(join(tmpdir(), "events-"));
  const db = {prepare:()=>({get:()=>({driver:"codex"})})} as unknown as Parameters<typeof firstInput>[1];
  try {
    const dir = join(home,".t3/userdata/logs/provider");
    mkdirSync(dir,{recursive:true});
    const event = {payload:{params:{tokenUsage:{last:{inputTokens:10,cachedInputTokens:9}}}}};
    writeFileSync(join(dir,"events.lead.log"),"["+time(1)+"] "+JSON.stringify({event}));
    assert.equal(await firstInput(home,db,"lead",now,now+1),undefined);
    assert.equal(await firstInput(home,db,"lead",now,now+2*hour),undefined);
    writeFileSync(join(dir,"events.lead.log.1"),"["+time(0)+"] {}");
    assert.equal(await firstInput(home,db,"lead",now,now+1),undefined);
    assert.deepEqual(await firstInput(home,db,"lead",now,now+2*hour),{uncached:1,cached:9});
  } finally {
    rmSync(home,{recursive:true,force:true});
  }
});

it("prices each repeated reviewer on the linked revision, including two runs after a switch", () => {
  const target = "test/repo#2";
  const jobs = ["first", "fixed", "fixed"].map((revision, i) => ({
    ...done, id:String(i), kind:"other" as const, start:now-(3-i)*hour/2, end:now-(2-i)*hour/2,
    review:{target,revision,seat:"reviewer"},
  }));
  const a = forecast(row,jobs,history,now);
  const result = reviewCost([a],new Set([target]),now-hour);
  assert.equal(result?.reviews, 1);
  assert.equal(result?.reviewHours, a.jobs.get("2")!.points / a.moveRate);
  assert.equal(reviewCost([a],new Set(["other/repo#2"]),now-hour)?.reviews, 0);
});
