// Native T3 workflow: change lifecycle (M6).
// Orchestrates explore -> dual intent-check -> approval (shared) -> implement -> verify -> dual review -> outcome map.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

const { workflow, step, agent, ask } = T3;

const LOG_PATH = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-ops",
  "workflows.jsonl",
);

function logStage(runName: string, stage: string, outcome: string, durationMs: number): void {
  fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
  fs.appendFileSync(
    LOG_PATH,
    JSON.stringify({
      utc: new Date().toISOString(),
      workflow: "change",
      run: runName,
      stage,
      outcome,
      duration_ms: durationMs,
    }) + "\n",
    "utf8",
  );
}

workflow(
  "change",
  {
    version: 1,
    payload: Schema.Struct({
      name: Schema.String,
      project: Schema.String,
      bar: Schema.Literals(["personal", "shared"]),
      goal: Schema.String,
    }),
    returns: Schema.Struct({
      name: Schema.String,
      outcome: Schema.String,
      summary: Schema.String,
    }),
  },
  Effect.fn(function* (payload: {
    name: string;
    project: string;
    bar: "personal" | "shared";
    goal: string;
  }) {
    const t0 = Date.now();

    const plan = yield* agent("explore-and-intent", {
      project: payload.project,
      model: "claude-sonnet-5-5",
      title: `Explore: ${payload.name}`,
      brief:
        `Seat: Planner — Sonnet 5.5 high (via Claude Code)\n` +
        `Bar: ${payload.project} = ${payload.bar}\n\n` +
        `Explore the repository and produce a concise, verifiable intent (goal, constraints, executable checks) for:\n${payload.goal}`,
      timeout: "15 minutes",
    });
    logStage(payload.name, "explore", "completed", Date.now() - t0);

    // Dual fresh-context intent check (Opus 5.5 + Gemini 4 Neon)
    const opusIntent = yield* agent("intent-check-opus", {
      project: payload.project,
      model: "claude-opus-5-5",
      title: `Intent check (Opus): ${payload.name}`,
      brief:
        `Seat: Reviewer — Opus 5.5 medium (via Claude Code)\nBar: ${payload.project} = ${payload.bar}\n\n` +
        `Review this intent for missing requirements, edge cases, and weak checks:\n\n${plan?.reply ?? ""}`,
      timeout: "10 minutes",
    });

    const neonIntent = yield* agent("intent-check-neon", {
      project: payload.project,
      model: "gemini-4-neon",
      title: `Intent check (Neon): ${payload.name}`,
      brief:
        `Seat: Reviewer — Gemini 4 Neon (high)\nBar: ${payload.project} = ${payload.bar}\n\n` +
        `Review this intent for missing requirements, edge cases, and weak checks:\n\n${plan?.reply ?? ""}`,
      timeout: "10 minutes",
    });
    logStage(payload.name, "intent-check", "completed", Date.now() - t0);

    if (payload.bar === "shared") {
      const approval = yield* ask("approve-intent", {
        title: `Approve shared-bar intent for "${payload.name}"?`,
        choices: [
          { value: "approve", description: "Intent looks good — proceed to implementation" },
          { value: "revise", description: "Needs changes", requireReason: true },
        ],
      });
      if (approval.choice !== "approve") {
        logStage(payload.name, "intent-approval", "rejected", Date.now() - t0);
        return { name: payload.name, outcome: "rejected", summary: "Intent not approved by owner." };
      }
    }

    const impl = yield* agent("implement", {
      project: payload.project,
      model: "claude-sonnet-5-5",
      title: `Implement: ${payload.name}`,
      brief:
        `Seat: Builder — Sonnet 5.5 high (via Claude Code)\nBar: ${payload.project} = ${payload.bar}\n\n` +
        `Implement the approved intent, run all verification checks, and address these intent-check notes:\n` +
        `Opus: ${String(opusIntent?.reply ?? "").slice(0, 1500)}\n` +
        `Neon: ${String(neonIntent?.reply ?? "").slice(0, 1500)}`,
      timeout: "30 minutes",
    });
    logStage(payload.name, "implement", "completed", Date.now() - t0);

    // Dual fresh-context diff review (Opus 5.5 + Gemini 4 Neon)
    const opusReview = yield* agent("diff-review-opus", {
      project: payload.project,
      model: "claude-opus-5-5",
      title: `Diff review (Opus): ${payload.name}`,
      brief:
        `Seat: Reviewer — Opus 5.5 medium (via Claude Code)\nBar: ${payload.project} = ${payload.bar}\n\n` +
        `Perform a fresh-context diff review against the goal (${payload.goal}) and design-principles.md. Do not edit files.`,
      timeout: "15 minutes",
    });

    const neonReview = yield* agent("diff-review-neon", {
      project: payload.project,
      model: "gemini-4-neon",
      title: `Diff review (Neon): ${payload.name}`,
      brief:
        `Seat: Reviewer — Gemini 4 Neon (high)\nBar: ${payload.project} = ${payload.bar}\n\n` +
        `Perform a fresh-context diff review against the goal (${payload.goal}) and design-principles.md. Do not edit files.`,
      timeout: "15 minutes",
    });

    yield* step(
      "record-completion",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.fn(function* () {
        logStage(payload.name, "end", "completed", Date.now() - t0);
        return { ok: true };
      }),
    );

    const summary =
      `Impl: ${String(impl?.reply ?? "").slice(0, 300)} | ` +
      `Opus: ${String(opusReview?.reply ?? "").slice(0, 200)} | ` +
      `Neon: ${String(neonReview?.reply ?? "").slice(0, 200)}`;
    return { name: payload.name, outcome: "completed", summary };
  }),
);
