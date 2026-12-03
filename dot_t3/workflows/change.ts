// Native T3 workflow: change lifecycle (M6, hardened in F1.0).
// Orchestrates explore -> dual intent-check -> approval (shared) -> isolated worktree -> implement -> verify -> dual review -> completion log.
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

function appendStageLog(runName: string, stage: string, outcome: string, durationMs?: number): void {
  fs.mkdirSync(path.dirname(LOG_PATH), { recursive: true });
  const row: Record<string, unknown> = {
    utc: new Date().toISOString(),
    workflow: "change",
    run: runName,
    stage,
    outcome,
  };
  if (typeof durationMs === "number") {
    row.duration_ms = Math.max(0, Math.round(durationMs));
  }
  fs.appendFileSync(LOG_PATH, JSON.stringify(row) + "\n", "utf8");
}

function slugify(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "run";
}

function markStageStart(stepName: string) {
  return step(
    stepName,
    { returns: Schema.Struct({ startedAtMs: Schema.Number }) },
    Effect.gen(function* () {
      return { startedAtMs: Date.now() };
    }),
  );
}

workflow(
  "change",
  {
    version: 1,
    payload: Schema.Struct({
      name: Schema.String,
      project: Schema.String,
      projectPath: Schema.optionalKey(Schema.String),
      bar: Schema.Literals(["personal", "shared"]),
      goal: Schema.String,
      ownerIntent: Schema.optionalKey(Schema.String),
      branch: Schema.optionalKey(Schema.String),
      verifyCommand: Schema.optionalKey(Schema.String),
    }),
    returns: Schema.Struct({
      name: Schema.String,
      outcome: Schema.String,
      worktreePath: Schema.String,
      branch: Schema.String,
      summary: Schema.String,
    }),
  },
  Effect.fn(function* (payload: {
    name: string;
    project: string;
    projectPath?: string;
    bar: "personal" | "shared";
    goal: string;
    ownerIntent?: string;
    branch?: string;
    verifyCommand?: string;
  }) {
    const repoPath = payload.projectPath || payload.project;
    const ownerIntentBlock = payload.ownerIntent?.trim()
      ? `\n\n## Owner Intent (verbatim — takes precedence)\n${payload.ownerIntent.trim()}\n`
      : "";

    const exploreMark = yield* markStageStart("mark-explore-start");
    const plan = yield* agent("explore-and-intent", {
      project: payload.project,
      model: PLANNER_MODEL,
      title: `Explore: ${payload.name}`,
      brief:
        `Seat: Planner — Sonnet 5.5 high (via Claude Code)\n` +
        `Bar: ${payload.project} = ${payload.bar}\n` +
        `Local repo path: ${repoPath}\n\n` +
        `Explore the repository and produce a concise, verifiable plan (goal, constraints, files to edit, executable checks) for:\n${payload.goal}` +
        ownerIntentBlock,
      timeout: "15 minutes",
    });
    const planText = String(plan?.value ?? "").trim();
    yield* step(
      "log-explore",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendStageLog(payload.name, "explore-and-intent", "completed", Date.now() - exploreMark.startedAtMs);
        return { ok: true };
      }),
    );

    // Dual fresh-context intent check (Opus 5.5 + Gemini 4 Neon) against Owner Intent verbatim
    const intentCheckMark = yield* markStageStart("mark-intent-check-start");
    const intentCheckPrompt =
      `Review this plan against the goal (${payload.goal}) and Owner Intent below for missing requirements, edge cases, and weak checks:\n` +
      ownerIntentBlock +
      `\n## Proposed Plan\n${planText}`;

    const opusIntent = yield* agent("intent-check-opus", {
      project: payload.project,
      model: REVIEWER_OPUS,
      title: `Intent check (Opus): ${payload.name}`,
      brief: `Seat: Reviewer — Opus 5.5 medium (via Claude Code)\nBar: ${payload.project} = ${payload.bar}\n\n${intentCheckPrompt}`,
      timeout: "10 minutes",
    });

    const neonIntent = yield* agent("intent-check-neon", {
      project: payload.project,
      model: REVIEWER_NEON,
      title: `Intent check (Neon): ${payload.name}`,
      brief: `Seat: Reviewer — Gemini 4 Neon (high)\nBar: ${payload.project} = ${payload.bar}\n\n${intentCheckPrompt}`,
      timeout: "10 minutes",
    });

    yield* step(
      "log-intent-check",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendStageLog(payload.name, "intent-check", "completed", Date.now() - intentCheckMark.startedAtMs);
        return { ok: true };
      }),
    );

    if (payload.bar === "shared") {
      const approvalMark = yield* markStageStart("mark-approval-start");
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
            appendStageLog(payload.name, "intent-approval", `rejected:${choice}`, Date.now() - approvalMark.startedAtMs);
            appendStageLog(payload.name, "end", `rejected:${choice}`);
            return { ok: true };
          }),
        );
        return {
          name: payload.name,
          outcome: `rejected:${choice}`,
          worktreePath: "",
          branch: "",
          summary: "Intent not approved by owner.",
        };
      }
      yield* step(
        "log-approved",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendStageLog(payload.name, "intent-approval", "approved", Date.now() - approvalMark.startedAtMs);
          return { ok: true };
        }),
      );
    }

    // Create an isolated git worktree so main is never edited in-place.
    // Fails closed if git worktree creation fails or if the target branch already exists (-b, never -B).
    const wt = yield* step(
      "prepare-worktree",
      {
        returns: Schema.Struct({
          ok: Schema.Boolean,
          worktreePath: Schema.String,
          branch: Schema.String,
          detail: Schema.String,
        }),
      },
      Effect.gen(function* () {
        const t0 = Date.now();
        const slug = slugify(payload.name);
        const branch = payload.branch?.trim() || `change/${slug}`;
        const worktreePath = path.join(os.tmpdir(), `t3-change-${slug}-${Date.now()}`);
        try {
          execFileSync("git", ["-C", repoPath, "rev-parse", "--git-dir"], {
            encoding: "utf8",
            timeout: 10_000,
          });
        } catch {
          appendStageLog(payload.name, "prepare-worktree", "no-git-repo", Date.now() - t0);
          appendStageLog(payload.name, "end", "worktree-failed");
          return { ok: false, worktreePath: "", branch, detail: `not a git repo: ${repoPath}` };
        }
        let baseRef = "HEAD";
        try {
          execFileSync("git", ["-C", repoPath, "rev-parse", "--verify", "origin/main"], {
            encoding: "utf8",
            timeout: 10_000,
          });
          baseRef = "origin/main";
        } catch {
          baseRef = "HEAD";
        }
        try {
          execFileSync("git", ["-C", repoPath, "worktree", "add", "-b", branch, worktreePath, baseRef], {
            encoding: "utf8",
            timeout: 30_000,
          });
          appendStageLog(payload.name, "prepare-worktree", "created", Date.now() - t0);
          return { ok: true, worktreePath, branch, detail: `created from ${baseRef}` };
        } catch (err) {
          appendStageLog(payload.name, "prepare-worktree", "failed", Date.now() - t0);
          appendStageLog(payload.name, "end", "worktree-failed");
          return { ok: false, worktreePath: "", branch, detail: String(err).slice(0, 240) };
        }
      }),
    );

    if (!wt.ok || !wt.worktreePath) {
      return {
        name: payload.name,
        outcome: "worktree-failed",
        worktreePath: "",
        branch: wt.branch,
        summary: wt.detail,
      };
    }

    const workDir = wt.worktreePath;
    const implMark = yield* markStageStart("mark-implement-start");
    const impl = yield* agent("implement", {
      project: payload.project,
      model: BUILDER_MODEL,
      title: `Implement: ${payload.name}`,
      workspace: { type: "existing_worktree", worktreePath: workDir, branch: wt.branch },
      brief:
        `Seat: Builder — Sonnet 5.5 high (via Claude Code)\nBar: ${payload.project} = ${payload.bar}\n` +
        `Isolated worktree: ${workDir} (branch ${wt.branch})\n\n` +
        `Edit files ONLY inside ${workDir}. Do not touch main directly.\n\n` +
        `Goal:\n${payload.goal}` +
        ownerIntentBlock +
        `\nApproved plan:\n${planText}\n\n` +
        `Address these intent-check notes and run all verification checks:\n` +
        `Opus: ${String(opusIntent?.value ?? "").slice(0, 1500)}\n` +
        `Neon: ${String(neonIntent?.value ?? "").slice(0, 1500)}`,
      timeout: "30 minutes",
    });
    yield* step(
      "log-implement",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendStageLog(payload.name, "implement", "completed", Date.now() - implMark.startedAtMs);
        return { ok: true };
      }),
    );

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
        const t0 = Date.now();
        let diffStat = "";
        try {
          diffStat = execFileSync("git", ["-C", workDir, "diff", "--stat", "origin/main...HEAD"], {
            encoding: "utf8",
            timeout: 10_000,
          }).trim();
        } catch {
          diffStat = "";
        }
        if (!diffStat) {
          try {
            diffStat = execFileSync("git", ["-C", workDir, "diff", "--stat", "HEAD"], {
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
              cwd: workDir,
              encoding: "utf8",
              timeout: 120_000,
            });
          } catch (err) {
            appendStageLog(payload.name, "verify", "failed", Date.now() - t0);
            appendStageLog(payload.name, "end", "verify-failed");
            return { ok: false, diffStat, detail: String(err).slice(0, 240) };
          }
        }
        appendStageLog(payload.name, "verify", "passed", Date.now() - t0);
        return { ok: true, diffStat, detail: "passed" };
      }),
    );

    if (!verify.ok) {
      return {
        name: payload.name,
        outcome: "verify-failed",
        worktreePath: workDir,
        branch: wt.branch,
        summary: verify.detail,
      };
    }

    // Dual fresh-context diff review (Opus 5.5 + Gemini 4 Neon) against Owner Intent verbatim
    const reviewMark = yield* markStageStart("mark-review-start");
    const reviewPrompt =
      `Goal: ${payload.goal}\n` +
      ownerIntentBlock +
      `\nDiff stat in worktree ${workDir}:\n${verify.diffStat}\n\n` +
      `Inspect the git diff in ${workDir} against the goal, Owner Intent above, and design-principles.md. ` +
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
        appendStageLog(payload.name, "diff-review", finalOutcome, Date.now() - reviewMark.startedAtMs);
        appendStageLog(payload.name, "end", finalOutcome);
        return { ok: true };
      }),
    );

    const summary =
      `Worktree: ${workDir} (${wt.branch}) | ` +
      `Impl: ${String(impl?.value ?? "").slice(0, 180)} | ` +
      `Opus: ${opusText.slice(0, 180)} | ` +
      `Neon: ${neonText.slice(0, 180)}`;
    return { name: payload.name, outcome: finalOutcome, worktreePath: workDir, branch: wt.branch, summary };
  }),
);
