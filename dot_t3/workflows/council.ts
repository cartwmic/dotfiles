// Manual T3 workflow, started by `council-start`. Starts all required council seats
// (Claude, Codex, Gemini by default) from seat-models together with the same inputs,
// and refuses before starting any seat if a required company is missing or blocked.
import * as os from "node:os";
import * as path from "node:path";
import { checkCouncilReadiness, selectCouncilSeats } from "../../.local/share/agent-harness/change/council.ts";
import type { PaceListSnapshot, UsageLimitsSnapshot } from "../../.local/share/agent-harness/change/council.ts";
import { harnessOfInstance, loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { endNoticeOnce, readThreadId } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";

const { workflow, agent } = T3;

const SeatResult = Schema.Struct({
  name: Schema.String,
  company: Schema.String,
  outcome: Schema.String,
  threadId: Schema.String,
  summary: Schema.String,
});

function readJsonCommand(bin: string, args: string[], cwd: string) {
  return runCommand(bin, args, { timeout: 30_000, cwd }).then((r) => {
    if (r.code !== 0) return null;
    try { return JSON.parse(r.stdout); } catch { return null; }
  }).catch(() => null);
}

workflow("council", {
  version: 1,
  payload: Schema.Struct({
    title: Schema.String,
    brief: Schema.String,
    project: Schema.optionalKey(Schema.String),
    only: Schema.optionalKey(Schema.Array(Schema.String)),
    quote: Schema.optionalKey(Schema.String),
    messageId: Schema.optionalKey(Schema.String),
    notifyThreadId: Schema.optionalKey(Schema.String),
  }),
  returns: Schema.Struct({
    outcome: Schema.String,
    summary: Schema.String,
    seats: Schema.Array(SeatResult),
  }),
}, Effect.fn(function* (p, run: { id: string }) {
  const home = os.homedir();
  const notify = (outcome: string, summary: string) => Effect.promise(async () => {
    const { threadId, source } = readThreadId(p.notifyThreadId);
    if (!threadId) return;
    await endNoticeOnce(
      (bin, args, opts) => runCommand(bin, args, { ...opts, cwd: home }),
      "council",
      run.id,
      { run: run.id, threadId, threadSource: source },
      { outcome, summary },
    );
  });

  const selection = selectCouncilSeats(loadSeatModels().reviewers, {
    only: p.only ? [...p.only] : undefined,
    quote: p.quote,
    messageId: p.messageId,
  });
  if (!selection.ok) {
    yield* notify("refused", selection.reason);
    return { outcome: "refused", summary: selection.reason, seats: [] };
  }

  const [usage, pace]: [UsageLimitsSnapshot | null, PaceListSnapshot | null] = yield* Effect.promise(() =>
    Promise.all([
      readJsonCommand(path.join(home, ".local/bin/t3"), ["usage", "limits", "--json"], home),
      readJsonCommand(path.join(home, ".local/bin/pace-check"), ["list", "--json"], home),
    ]),
  );
  const readiness = checkCouncilReadiness(selection.seats, usage, pace);
  if (!readiness.ok) {
    const reason = "Refused: cannot start council (" + readiness.blockers.join("; ") + "). Started no seats; tell the Coordinator.";
    yield* notify("refused", reason);
    return { outcome: "refused", summary: reason, seats: [] };
  }

  const brief = selection.waiver
    ? `Owner waiver (${selection.waiver.messageId}): "${selection.waiver.quote}"\n\n${p.brief}`
    : p.brief;

  const seats = yield* Effect.all(
    selection.seats.map((seat) =>
      Effect.gen(function* () {
        const res = yield* agent.try("council-" + seat.name, {
          ...(p.project ? { project: p.project } : {}),
          interactionMode: harnessOfInstance(seat.instanceId) === "claude" ? "default" : "plan",
          model: modelOf(seat),
          title: `Council (${seat.company}): ${p.title}`,
          brief,
          timeout: "20 minutes",
        });
        return {
          name: seat.name,
          company: seat.company,
          outcome: res.outcome ?? "unknown",
          threadId: res.thread?.threadId ?? "",
          summary: typeof res.value === "string" ? res.value.slice(0, 400) : "",
        };
      }),
    ),
    { concurrency: "unbounded" },
  );

  const ok = seats.every((s) => s.outcome === "done");
  const summary = `Council "${p.title}" (${seats.map((s) => `${s.company}:${s.outcome}`).join(", ")})`;
  yield* notify(ok ? "done" : "incomplete", summary);
  return { outcome: ok ? "done" : "incomplete", summary, seats };
}));
