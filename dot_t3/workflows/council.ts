// Manual T3 workflow started by `council-start`. Reuses review.ts seat/notice helpers.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { checkCouncilReadiness, selectCouncilSeats } from "../../.local/share/agent-harness/workflow_clients/council.ts";
import { harnessOfInstance, loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { endNoticeOnce, readThreadId } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";

const { workflow, agent } = T3;
const SeatResult = Schema.Struct({ name: Schema.String, company: Schema.String, outcome: Schema.String, threadId: Schema.String });

const readJson = (bin: string, args: string[], cwd: string) =>
  runCommand(bin, args, { timeout: 30_000, cwd }).then((r) => (r.code === 0 ? JSON.parse(r.stdout) : null)).catch(() => null);

function readStoppedPlans(home: string): string[] {
  try {
    const q = JSON.parse(fs.readFileSync(path.join(home, ".local/state/pace-check/queue.json"), "utf8"));
    return Array.isArray(q?.stopped_plans) ? q.stopped_plans.map((s: any) => (typeof s === "string" ? s : s?.plan ?? "")).filter(Boolean) : [];
  } catch { return []; }
}

workflow("council", {
  version: 1,
  payload: Schema.Struct({
    title: Schema.String, brief: Schema.String,
    project: Schema.optionalKey(Schema.String), only: Schema.optionalKey(Schema.Array(Schema.String)),
    quote: Schema.optionalKey(Schema.String), messageId: Schema.optionalKey(Schema.String),
    notifyThreadId: Schema.optionalKey(Schema.String),
  }),
  returns: Schema.Struct({ outcome: Schema.String, summary: Schema.String, seats: Schema.Array(SeatResult) }),
}, Effect.fn(function* (p, run: { id: string }) {
  const home = os.homedir();
  const notify = (outcome: string, summary: string) => Effect.promise(async () => {
    const { threadId, source } = readThreadId(p.notifyThreadId);
    if (threadId) await endNoticeOnce((b, a, o) => runCommand(b, a, { ...o, cwd: home }), "council", run.id, { run: run.id, threadId, threadSource: source }, { outcome, summary });
  });

  const sel = selectCouncilSeats(loadSeatModels().reviewers, { only: p.only ? [...p.only] : undefined, quote: p.quote, messageId: p.messageId });
  if (!sel.ok) { yield* notify("refused", sel.reason); return { outcome: "refused", summary: sel.reason, seats: [] }; }

  const [usage, pace] = yield* Effect.promise(() => Promise.all([
    readJson(path.join(home, ".local/bin/t3"), ["usage", "limits", "--json"], home),
    readJson(path.join(home, ".local/bin/pace-check"), ["list", "--json"], home),
  ]));
  const ready = checkCouncilReadiness(sel.seats, usage, pace, readStoppedPlans(home));
  if (!ready.ok) {
    const reason = `Refused: cannot start council (${ready.blockers.join("; ")}). Started no seats; tell the Coordinator.`;
    yield* notify("refused", reason);
    return { outcome: "refused", summary: reason, seats: [] };
  }

  const brief = sel.waiver ? `Owner waiver (${sel.waiver.messageId}): "${sel.waiver.quote}"\n\n${p.brief}` : p.brief;
  const seats = yield* Effect.all(sel.seats.map((seat) => Effect.gen(function* () {
    const res = yield* agent.try("council-" + seat.name, {
      ...(p.project ? { project: p.project } : {}),
      interactionMode: harnessOfInstance(seat.instanceId) === "claude" ? "default" : "plan",
      model: modelOf(seat), title: `Council (${seat.company}): ${p.title}`, brief, timeout: "20 minutes",
    });
    return { name: seat.name, company: seat.company, outcome: res.outcome ?? "unknown", threadId: res.thread?.threadId ?? "" };
  })), { concurrency: "unbounded" });

  const outcome = seats.every((s) => s.outcome === "done") ? "done" : "incomplete";
  const summary = `Council "${p.title}" (${seats.map((s) => `${s.company}:${s.outcome}`).join(", ")})`;
  yield* notify(outcome, summary);
  return { outcome, summary, seats };
}));
