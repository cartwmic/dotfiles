import assert from "node:assert/strict";
import { it } from "node:test";
import { account, choose, forecast, nextMove, pool, assessHandoff, measuredTurn, availableAccounts } from "../../dot_local/share/steward-checks/job-pace.ts";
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
  const previous = history.map(h => ({ ...h, at: time((Date.parse(h.at) - now) / hour - 1), resetsAt: time(-0.05) }));
  const readings = [...previous, { ...history[2]!, usedPercent: 0, resetsAt: time(168) }];
  const renewed = { ...row, expected: undefined, left: 100, resetsAt: time(168), perHour: null, mayUsePerHour: 100 / 168 };
  const past = { ...done, start: now - 5 * hour, end: now - hour };
  const samples = [{ ...previous[0]!, at: time(-5) }, ...readings];
  const idle = forecast(renewed, [past], samples, now);
  const busy = forecast(renewed, [past, { ...lead("A"), end: null }], samples, now);
  assert.equal(choose([idle], "lead")?.key, "codex");
  assert.ok(busy.pending > 0);
  const spare = forecast({ ...row, driver: "claudeAgent" }, [done], history, now);
  assert.equal(choose([busy], "lead"), undefined);
  assert.equal(choose([busy, spare], "lead")?.key, "claudeAgent");
});
it("Google Claude cannot borrow Gemini's short allowance", () => {
  const a = { ...row, driver: "antigravity", scope: "Claude and GPT", sessionLeft: 2, sessionResetsAt: time(4) };
  assert.equal(pool("antigravity", "claude-example"), account(a));
  assert.notEqual(pool("antigravity", "gemini-example"), account(a));
  assert.equal(choose([forecast(a, [done], history, now)], "lead"), undefined);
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
  assert.equal(move([{ ...lead("costly"), history: 1e6 }]), undefined);
});

it("a start reserves its account until a newer reading", () => {
  const dest = forecast(row, [done], history, now);
  const starts = [{ key: dest.key, at: time(0) }];
  assert.equal(choose(availableAccounts([dest], starts), "lead"), undefined);
  assert.equal(choose(availableAccounts([{ ...dest, at: now + 1 }], starts), "lead")?.key, dest.key);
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
