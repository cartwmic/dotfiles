// Native T3 workflow: change lifecycle (M6).
// Orchestrates explore -> dual intent-check -> approval (shared) -> implement -> verify -> dual review -> completion log.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";

const { workflow, step, agent, ask } = T3;

const LOG_PATH = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-ops",
  "workflows.jsonl",
);

const PLANNER_MODEL = { instanceId: "seat-planner", model: "claude-sonnet-5-5" };
const BUILDER_MODEL = { instanceId: "seat-builder", model: "claude-sonnet-5-5" };
const REVIEWER_OPUS = { instanceId: "seat-reviewer", model: "claude-opus-5-5", options: [{ id: "effort", value: "medium" }] };
const REVIEWER_NEON = { instanceId: "antigravity", model: "gemini-4-neon", options: [{ id: "thought_level", value: "high" }] };

function appendStageLog(runName: string, stage: string, outcome: string): void {
  fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
  fs.appendFileSync(
    LOG_PATH,
    JSON.stringify({
      utc: new Date().toISOString(),
      workflow: "change",
      run: runName,
      stage,
      outcome,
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
      verifyCommand: Schema.optionalKey(Schema.String),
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
    verifyCommand?: string;
  }) {
    const plan = yield* agent("explore-and-intent", {
      project: payload.project,
      model: PLANNER_MODEL,
      title: `Explore: ${payload.name}`,
      brief:
        `Seat: Planner — Sonnet 5.5 high (via Claude Code)\n` +
        `Bar: ${payload.project} = ${payload.bar}\n\n` +
        `Explore the repository and produce a concise, verifiable intent (goal, constraints, executable checks) for:\n${payload.goal}`,
      timeout: "15 minutes",
    });
    const planText = String(plan?.value ?? "").trim();

    // Dual fresh-context intent check (Opus 5.5 + Gemini 4 Neon)
    const opusIntent = yield* agent("intent-check-opus", {
      project: payload.project,
      model: REVIEWER_OPUS,
      title: `Intent check (Opus): ${payload.name}`,
      brief:
        `Seat: Reviewer — Opus 5.5 medium (via Claude Code)\nBar: ${payload.project} = ${payload.bar}\n\n` +
        `Review this intent against goal (${payload.goal}) for missing requirements, edge cases, and weak checks:\n\n${planText}`,
      timeout: "10 minutes",
    });

    const neonIntent = yield* agent("intent-check-neon", {
      project: payload.project,
      model: REVIEWER_NEON,
      title: `Intent check (Neon): ${payload.name}`,
      brief:
        `Seat: Reviewer — Gemini 4 Neon (high)\nBar: ${payload.project} = ${payload.bar}\n\n` +
        `Review this intent against goal (${payload.goal}) for missing requirements, edge cases, and weak checks:\n\n${planText}`,
      timeout: "10 minutes",
    });

    if (payload.bar === "shared") {
      const approvalOpt = yield* ask("approve-intent", {
        title: `Approve shared-bar intent for "${payload.name}"?`,
        choices: [
          { value: "approve", description: "Intent looks good — proceed to implementation" },
          { value: "revise", description: "Needs changes", requireReason: true },
        ],
      });
      const choice = Option.isSome(approvalOpt) ? approvalOpt.value.choice : "timeout";
      if (choice !== "approve") {
        yield* step(
          "log-rejected",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendStageLog(payload.name, "intent-approval", `rejected:${choice}`);
            return { ok: true };
          }),
        );
        return { name: payload.name, outcome: `rejected:${choice}`, summary: "Intent not approved by owner." };
      }
    }

    const impl = yield* agent("implement", {
      project: payload.project,
      model: BUILDER_MODEL,
      title: `Implement: ${payload.name}`,
      brief:
        `Seat: Builder — Sonnet 5.5 high (via Claude Code)\nBar: ${payload.project} = ${payload.bar}\n\n` +
        `Goal:\n${payload.goal}\n\n` +
        `Approved intent:\n${planText}\n\n` +
        `Address these intent-check notes and run all verification checks:\n` +
        `Opus: ${String(opusIntent?.value ?? "").slice(0, 1500)}\n` +
        `Neon: ${String(neonIntent?.value ?? "").slice(0, 1500)}`,
      timeout: "30 minutes",
    });

    const verify = yield* step(
      "verify-change",
      {
        returns: Schema.Struct({
          ok: Schema.Boolean,
          diffStat: Schema.String,
          detail: Schema.String,
        }),
      },
      Effect.gen(function* () {
        let diffStat = "";
        try {
          diffStat = execFileSync("git", ["-C", payload.project, "diff", "--stat", "origin/main...HEAD"], {
            encoding: "utf8",
            timeout: 10_000,
          }).trim();
          if (!diffStat) {
            diffStat = execFileSync("git", ["-C", payload.project, "diff", "--stat", "HEAD"], {
              encoding: "utf8",
              timeout: 10_000,
            }).trim();
          }
        } catch {
          try {
            diffStat = execFileSync("git", ["-C", payload.project, "diff", "--stat", "HEAD"], {
              encoding: "utf8",
              timeout: 10_000,
            }).trim();
          } catch {
            diffStat = "(diff stat unavailable)";
          }
        }
        if (payload.verifyCommand) {
          try {
            execFileSync("sh", ["-c", payload.verifyCommand], {
              cwd: payload.project,
              encoding: "utf8",
              timeout: 120_000,
            });
          } catch (err) {
            appendStageLog(payload.name, "verify", "failed");
            return { ok: false, diffStat, detail: String(err).slice(0, 240) };
          }
        }
        appendStageLog(payload.name, "verify", "passed");
        return { ok: true, diffStat, detail: "passed" };
      }),
    );

    if (!verify.ok) {
      return { name: payload.name, outcome: "verify-failed", summary: verify.detail };
    }

    // Dual fresh-context diff review (Opus 5.5 + Gemini 4 Neon)
    const reviewPrompt =
      `Goal: ${payload.goal}\n` +
      `Diff stat in ${payload.project}:\n${verify.diffStat}\n\n` +
      `Inspect the git diff in ${payload.project} against the goal and design-principles.md. ` +
      `Do not edit files. Begin your reply with VERDICT: PASS or VERDICT: FAIL.`;

    const opusReview = yield* agent("diff-review-opus", {
      project: payload.project,
      model: REVIEWER_OPUS,
      title: `Diff review (Opus): ${payload.name}`,
      brief: `Seat: Reviewer — Opus 5.5 medium (via Claude Code)\nBar: ${payload.project} = ${payload.bar}\n\n${reviewPrompt}`,
      timeout: "15 minutes",
    });

    const neonReview = yield* agent("diff-review-neon", {
      project: payload.project,
      model: REVIEWER_NEON,
      title: `Diff review (Neon): ${payload.name}`,
      brief: `Seat: Reviewer — Gemini 4 Neon (high)\nBar: ${payload.project} = ${payload.bar}\n\n${reviewPrompt}`,
      timeout: "15 minutes",
    });

    const opusText = String(opusReview?.value ?? "").trim();
    const neonText = String(neonReview?.value ?? "").trim();
    const bothPassed =
      /^VERDICT:\s*PASS\b/im.test(opusText) && /^VERDICT:\s*PASS\b/im.test(neonText);
    const finalOutcome = bothPassed ? "completed" : "review-failed";

    yield* step(
      "record-completion",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendStageLog(payload.name, "end", finalOutcome);
        return { ok: true };
      }),
    );

    const summary =
      `Impl: ${String(impl?.value ?? "").slice(0, 200)} | ` +
      `Opus: ${opusText.slice(0, 200)} | ` +
      `Neon: ${neonText.slice(0, 200)}`;
    return { name: payload.name, outcome: finalOutcome, summary };
  }),
);
