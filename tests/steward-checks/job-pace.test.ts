import assert from "node:assert/strict";
import { it } from "node:test";
import { account, choose, forecast, nextMove, pool } from "../../dot_local/share/steward-checks/job-pace.ts";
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
  const busy = forecast({ ...row, perHour: null, mayUsePerHour: 1 }, [done, { ...lead("A"), end: null }], history, now);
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

import { DatabaseSync } from "node:sqlite";
import { mkdtempSync, readFileSync, writeFileSync, rmSync, mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { dispatch } from "../../dot_local/share/steward-checks/job-dispatch.ts";

it("starts once after logging the quote, checks both readings before moving again and stops after a costly handoff", async (t) => {
  const home = mkdtempSync(join(tmpdir(), "pace-"));
  const old = { ...process.env };
  t.after(() => {
    for (const key of Object.keys(process.env)) if (!(key in old)) delete process.env[key];
    Object.assign(process.env, old);
    rmSync(home, { recursive: true, force: true });
  });
  const dbPath = join(home, "state.sqlite"),
    fake = join(home, "t3"),
    pick = join(home, "pick"),
    calls = join(home, "calls");
  const db = new DatabaseSync(dbPath);
  t.after(() => db.close());
  Object.assign(process.env, {
    XDG_STATE_HOME: home,
    LEAD_NEXT_T3_DB: dbPath,
    SEAT_MODELS_PATH: resolve("tests/seat-models/fixtures/seat-models.json"),
    SEATS_POLICY_PATH: resolve("dot_local/share/agent-harness/seats/seats.json"),
    ASK_OWNER_T3_BIN: fake,
    WATCHDOG_LEAD_NEXT_BIN: pick,
    T3CODE_THREAD_ID: "parent",
  });
  db.exec(`CREATE TABLE orchestration_v2_projection_runs(thread_id,provider_instance_id,payload_json,requested_at,completed_at,status);
  CREATE TABLE orchestration_v2_projection_threads(thread_id,project_id,archived_at,deleted_at,active_provider_thread_id,payload_json);
  CREATE TABLE orchestration_v2_projection_messages(thread_id,role,created_at,payload_json);
  CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id,payload_json,thread_id,provider_instance_id,updated_at);
  CREATE TABLE orchestration_v2_projection_turn_items(thread_id,type,status,ordinal,updated_at,payload_json);`);
  function add(id: string, driver: string, start: number, end: number, settled: boolean) {
    db.prepare("INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?,?,?,?)").run(
      id,
      driver,
      JSON.stringify({ startedAt: time(start), modelSelection: { model: "model" } }),
      time(start),
      time(end),
      "completed",
    );
    db.prepare("INSERT INTO orchestration_v2_projection_threads VALUES(?,?,null,null,?,?)").run(
      id,
      "project",
      id,
      JSON.stringify({ createdBy: "agent", providerInstanceId: driver, settledAt: settled ? time(end) : null }),
    );
    db.prepare("INSERT INTO orchestration_v2_projection_messages VALUES(?,'user',?,?)").run(id, time(start), JSON.stringify({ text: "Seat: Lead" }));
    db.prepare("INSERT INTO orchestration_v2_projection_provider_threads VALUES(?,?,?,?,?)").run(
      id,
      JSON.stringify({ contextUsage: { usedTokens: settled ? 10000 : 100 } }),
      id,
      driver,
      time(end),
    );
  }
  add("past", "codex", -2, 0, true);
  add("source", "claudeAgent", -2, 0, true);
  add("moving", "claudeAgent", -0.1, 0, false);
  const log = join(home, "agent-ops/workflows.jsonl");
  writeFileSync(
    fake,
    `#!/bin/sh
echo "$2" >> "${calls}"
case "$2" in
show) echo '{"thread":{"projectId":"project","providerInstanceId":"claudeAgent","model":"model"}}';;
start) grep -q '"outcome":"estimate"' "${log}" || exit 1
cat > "${home}/sent"; echo '{"threadId":"started"}';;
configure) echo '{}';;
esac`,
    { mode: 0o700 },
  );
  writeFileSync(
    pick,
    `#!/bin/sh
echo '{"pick":{"item":{"key":"JOB-1"}},"models":[{"name":"astra","eligible":true}]}'`,
    { mode: 0o700 },
  );
  const brief = join(home, "brief");
  writeFileSync(brief, "Seat: Lead — previous model\nDo the work");
  const run = (args: string[] = []) => dispatch(home, home, [row, { ...row, driver: "claudeAgent", perHour: 6 }], history, args, now);
  assert.match(await run(["--start", "JOB-1", brief]), /Started started/);
  assert.match(readFileSync(join(home, "sent"), "utf8"), /^Seat: Lead.*Astra/);
  assert.match(await run(["--start", "JOB-1", brief]), /Wait|Already/);
  assert.equal(readFileSync(calls, "utf8").match(/start/g)?.length, 1);
  assert.equal(await run(), "No move");
  const state = join(home, "dispatch.json");
  writeFileSync(state, JSON.stringify({ since: time(-2), starts: [] }));
  assert.match(await run(), /Moved one/);
  assert.match(await run(), /Awaiting/);
  const saved = JSON.parse(readFileSync(state, "utf8"));
  saved.move.at = time(-0.09);
  writeFileSync(state, JSON.stringify(saved));
  db.prepare("INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?,?,?,?)").run(
    "moving",
    "codex",
    JSON.stringify({ startedAt: time(-0.08) }),
    time(-0.08),
    time(-0.02),
    "completed",
  );
  const dir = join(home, ".t3/userdata/logs/provider");
  mkdirSync(dir, { recursive: true });
  writeFileSync(
    join(dir, "events.moving.log"),
    "[" +
      time(-0.07) +
      "] NTIVE: " +
      JSON.stringify({ event: { payload: { params: { tokenUsage: { last: { inputTokens: 500, cachedInputTokens: 100 } } } } } }),
  );
  for (const [i, h] of [-1, -0.03].entries())
    db.prepare("INSERT INTO orchestration_v2_projection_turn_items VALUES('moving','command_execution','completed',?,?,?)").run(
      i,
      time(h),
      JSON.stringify({ input: "change review 5" }),
    );
  const result = await run();
  const handoff = JSON.parse(readFileSync(log, "utf8").trim().split("\n").at(-1)!);
  assert.equal(handoff.reviews, 1);
  assert.equal(handoff.reloaded, 100);
  assert.match(result, /Moves stopped/);
  assert.equal(await run(), "Moves disabled");
  assert.equal(readFileSync(calls, "utf8").match(/configure/g)?.length, 1);
});
