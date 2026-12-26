import { repeatShare } from "../../dot_local/share/steward-checks/job-records.ts";
import { announce, jobLog, rotation } from "../../dot_local/share/steward-checks/job-dispatch.ts";
import { readFileSync, mkdtempSync, rmSync, openSync, closeSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import assert from "node:assert/strict";
import { it } from "node:test";
import {
  account,
  choose,
  forecast,
  nextMove,
  pool,
  assessHandoff,
  measuredTurn,
  availableAccounts,
  fillEstimates,
  nextSlot,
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
  assert.equal(choose([busy], "lead"), undefined);
  assert.equal(choose([busy, spare], "lead")?.key, "claudeAgent");
});
it("Google Claude cannot borrow Gemini's short allowance", () => {
  const a = { ...row, driver: "antigravity", scope: "Claude and GPT", sessionLeft: 2, sessionResetsAt: time(4) };
  assert.equal(pool("antigravity", "claude-example"), account(a));
  assert.notEqual(pool("antigravity", "gemini-example"), account(a));
  assert.equal(choose([forecast(a, [done], history, now)], "lead"), undefined);
  assert.equal(choose([forecast({ ...a, sessionLeft: 25 }, [done], history, now)], "lead"), undefined);
  assert.ok(choose([forecast({ ...a, sessionLeft: 30 }, [done], history, now)], "lead"));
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

it("a start reserves its account until a newer reading", () => {
  const dest = forecast(row, [done], history, now);
  const starts = [{ key: dest.key, at: time(0) }];
  assert.equal(choose(availableAccounts([dest], starts), "lead"), undefined);
  assert.equal(choose(availableAccounts([{ ...dest, at: now + 1 }], starts), "lead"), undefined);
  assert.equal(choose(availableAccounts([{ ...dest, at: now + 1, reflectedAt: now + 1 }], starts), "lead")?.key, dest.key);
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
  const costly = assessHandoff(move, src, after, ms, 400, 1);
  assert.equal(costly.reloaded, 100);
  assert.match(costly.stopped!, /repeating work/);
  assert.match(assessHandoff(move, src, after, ms, undefined, 0).stopped!, /missing cache/);
  assert.equal(assessHandoff(move, src, after, ms, 0, 0).stopped, undefined);
});

it("an idle full week fits a whole lead, then waits until its cost is earned back", () => {
  const a = forecast({ ...row, expected: undefined, left: 100, perHour: 0, mayUsePerHour: 100 / 168, resetsAt: time(168) }, [done], history, now);
  const pick = choose([a], "lead");
  assert.ok(pick);
  const next = { codex: nextSlot(a, pick.quote.cost, now) };
  assert.equal(next.codex, now + 3.36 * hour);
  assert.equal(availableAccounts([{ ...a, now: now + hour }], [], undefined, next).length, 0);
  assert.equal(availableAccounts([{ ...a, now: next.codex }], [], undefined, next).length, 1);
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
  delete seats.lead_rotation;
  const fallback = rotation(seats);
  assert.equal(fallback[0]!.model, seats.lead.model);
  assert.ok(fallback.some((r) => r.tags?.includes("hard-build")));
  assert.ok(fallback.some((r) => r.instanceId === "codex"));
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
