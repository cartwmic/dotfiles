// Native T3 workflow: change lifecycle (M6, hardened in F1.0, seat models from seats/models.json in F1.2).
// Orchestrates explore -> intent-check (every configured reviewer) -> approval (shared) -> isolated worktree -> implement -> verify -> review (every configured reviewer) -> completion log.
// Models come from ~/.local/share/agent-harness/seats/models.json: no model id is written in this file. A missing or invalid file fails the run closed before any agent starts.
// When `notifyThreadId` is set, every way the run can end sends one short notice to that thread; a failed notice never changes the run's outcome.
// Reviewers of one stage run in parallel (payload `parallel: false` is the one-line way back to one after another). With `slices` of two or more, each slice is built in its own
// git worktree at the same time and merged back into the run's branch by a journaled step that fails closed on a conflict (outcome `slice-merge-conflict`); with none or one, a single builder works in the run's worktree.
// When `planeItem` (PROJECT-SEQ) is set, `plane-item transition` (CHANGE_PLANE_ITEM_BIN overrides the binary) moves that Plane work item to In Progress in a journaled step right before the builder starts; Plane being down is logged and never stops the run.
// When `ownerIntent` is set, `agent-check intent` (CHANGE_AGENT_CHECK_BIN overrides the binary) compares the proposed plan with it in a journaled step; its outcome is logged and passed to the builder, never a reason to end the run.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";
import { loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import type { SeatModels } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { agentCheckBin, runAgentCheckIntent, runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { planeItemBin, transitionPlaneItem } from "../../.local/share/agent-harness/workflow_clients/plane-item.ts";

const { workflow, step, agent, ask } = T3;

const LOG_PATH = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-ops",
  "workflows.jsonl",
);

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

interface SliceSpec {
  name: string;
  goal: string;
}
interface SliceRun {
  key: string;
  name: string;
  goal: string;
  branch: string;
  worktreePath: string;
}
const SliceRunsJson = Schema.Struct({ ok: Schema.Boolean, detail: Schema.String, json: Schema.String });

// The unique part of a slice's branch and worktree name: its position plus its slug, so two slices called alike never collide.
function sliceKey(index: number, name: string): string {
  return `${index + 1}-${slugify(name).slice(0, 24)}`;
}

// What a failed git call said, stdout and stderr together: a merge conflict names its files on stdout (`CONFLICT (content): Merge conflict in README.md`).
function gitErrorText(err: unknown): string {
  const e = err as { stdout?: unknown; stderr?: unknown };
  const text = [e.stdout, e.stderr].map((x) => String(x ?? "").trim()).filter(Boolean).join("\n");
  return text || String(err);
}

function git(dir: string, args: string[], timeout = 30_000): string {
  return execFileSync("git", ["-C", dir, ...args], { encoding: "utf8", timeout, stdio: ["ignore", "pipe", "pipe"] });
}

function removeSliceWorktrees(repoDir: string, slices: SliceRun[], deleteBranches: boolean): void {
  for (const s of slices) {
    try {
      git(repoDir, ["worktree", "remove", "--force", s.worktreePath]);
    } catch {
      // already gone
    }
    if (deleteBranches) {
      try {
        git(repoDir, ["branch", "-d", s.branch]);
      } catch {
        // kept: unmerged work is never thrown away
      }
    }
  }
}

// Runs the effects together when asked and there is more than one; otherwise one after another. The answers come back in the order given.
function runAll<T>(payload: { parallel?: boolean }, effects: ReturnType<typeof Effect.gen>[]) {
  return Effect.gen(function* () {
    if (payload.parallel !== false && effects.length > 1 && typeof Effect.all === "function") {
      return (yield* Effect.all(effects, { concurrency: "unbounded" })) as T[];
    }
    const out: T[] = [];
    for (const e of effects) out.push((yield* e) as T);
    return out;
  });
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

interface ChangeResult {
  name: string;
  outcome: string;
  worktreePath: string;
  branch: string;
  summary: string;
}

// Every way the run can end goes through here, so the notice is sent once and never skipped.
// agent.try returns { outcome: "failed" } instead of pausing the run, so a notice that cannot be delivered is logged and the real result is still returned.
function finish(payload: { name: string; notifyThreadId?: string }, result: ChangeResult) {
  return Effect.gen(function* () {
    const threadId = payload.notifyThreadId?.trim();
    if (!threadId) return result;
    const sent = yield* agent.try("notify-coordinator", {
      thread: { threadId },
      brief:
        `Change run "${payload.name}" ended: ${result.outcome}.\n` +
        `Branch: ${result.branch || "(none)"}\nWorktree: ${result.worktreePath || "(none)"}\n` +
        `Summary: ${result.summary.slice(0, 600)}\n\nReply with one line that you have noted it.`,
      timeout: "2 minutes",
    });
    yield* step(
      "log-notify",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendStageLog(payload.name, "notify", sent.outcome === "done" ? "sent" : "notify-failed");
        return { ok: true };
      }),
    );
    return result;
  });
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
      planeItem: Schema.optionalKey(Schema.String),
      branch: Schema.optionalKey(Schema.String),
      verifyCommand: Schema.optionalKey(Schema.String),
      notifyThreadId: Schema.optionalKey(Schema.String),
      parallel: Schema.optionalKey(Schema.Boolean),
      slices: Schema.optionalKey(Schema.Array(Schema.Struct({ name: Schema.String, goal: Schema.String }))),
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
    planeItem?: string;
    branch?: string;
    verifyCommand?: string;
    notifyThreadId?: string;
    parallel?: boolean;
    slices?: SliceSpec[];
  }) {
    const repoPath = payload.projectPath || payload.project;
    const ownerIntentBlock = payload.ownerIntent?.trim()
      ? `\n\n## Owner Intent (verbatim — takes precedence)\n${payload.ownerIntent.trim()}\n`
      : "";

    // Seat models come from seats/models.json, read once in a journaled step. A missing or invalid file ends the run before any agent starts.
    const cfg = yield* step(
      "load-seat-models",
      { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String, json: Schema.String }) },
      Effect.gen(function* () {
        try {
          return { ok: true, detail: "", json: JSON.stringify(loadSeatModels()) };
        } catch (err) {
          const detail = String((err as Error).message ?? err).slice(0, 240);
          appendStageLog(payload.name, "load-seat-models", "failed");
          appendStageLog(payload.name, "end", "config-failed");
          return { ok: false, detail, json: "" };
        }
      }),
    );
    if (!cfg.ok) {
      return yield* finish(payload, {
        name: payload.name,
        outcome: "config-failed",
        worktreePath: "",
        branch: "",
        summary: cfg.detail,
      });
    }
    const seats = JSON.parse(cfg.json) as SeatModels;

    const exploreMark = yield* markStageStart("mark-explore-start");
    const plan = yield* agent("explore-and-intent", {
      project: payload.project,
      model: modelOf(seats.planner),
      title: `Explore: ${payload.name}`,
      brief:
        `Seat: Planner — ${seats.planner.label}\n` +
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

    // `agent-check intent`: one cheap decision-model call asking whether the plan drops any owner intent. Only when the owner gave one. It runs without blocking
    // the event loop and never throws, so the outcome (passed, warn, blocked or error) is journaled and logged; the run goes on whatever it says, and the builder is told.
    const ownerIntentText = payload.ownerIntent?.trim() ?? "";
    const intentCheckNotes: string[] = [];
    if (ownerIntentText) {
      const agentCheck = yield* step(
        "check-intent",
        { returns: Schema.Struct({ outcome: Schema.String, detail: Schema.String }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          const res = yield* Effect.promise(() =>
            runAgentCheckIntent({
              bin: agentCheckBin(process.env.CHANGE_AGENT_CHECK_BIN),
              ownerIntent: ownerIntentText,
              asks: payload.goal,
              delivered: planText,
              turnKey: `change:${payload.name}`,
            }),
          );
          appendStageLog(payload.name, "check-intent", res.outcome, Date.now() - t0);
          return { outcome: res.outcome, detail: res.detail };
        }),
      );
      if (agentCheck.outcome === "blocked" || agentCheck.outcome === "warn") {
        intentCheckNotes.push(`agent-check intent: ${agentCheck.outcome} (${agentCheck.detail}): the plan may have dropped part of the Owner Intent`);
      }
    }

    // Fresh-context intent check by every configured reviewer, against Owner Intent verbatim.
    const intentCheckMark = yield* markStageStart("mark-intent-check-start");
    const intentCheckPrompt =
      `Review this plan against the goal (${payload.goal}) and Owner Intent below for missing requirements, edge cases, and weak checks:\n` +
      ownerIntentBlock +
      `\n## Proposed Plan\n${planText}`;

    const intentNotes: string[] = [...intentCheckNotes];
    const intentReplies = yield* runAll<string>(
      payload,
      seats.reviewers.map((r) =>
        Effect.gen(function* () {
          const res = yield* agent(`intent-check-${r.name}`, {
            project: payload.project,
            model: modelOf(r),
            title: `Intent check (${r.name}): ${payload.name}`,
            brief: `Seat: Reviewer — ${r.label}\nBar: ${payload.project} = ${payload.bar}\n\n${intentCheckPrompt}`,
            timeout: "10 minutes",
          });
          return `${r.name}: ${String(res?.value ?? "").slice(0, 1500)}`;
        }),
      ),
    );
    intentNotes.push(...intentReplies);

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
        return yield* finish(payload, {
          name: payload.name,
          outcome: `rejected:${choice}`,
          worktreePath: "",
          branch: "",
          summary: "Intent not approved by owner.",
        });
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
      return yield* finish(payload, {
        name: payload.name,
        outcome: "worktree-failed",
        worktreePath: "",
        branch: wt.branch,
        summary: wt.detail,
      });
    }

    const workDir = wt.worktreePath;
    const implMark = yield* markStageStart("mark-implement-start");
    const sliceSpecs = payload.slices ?? [];
    const useSlices = sliceSpecs.length >= 2;
    const builderBrief = (where: string, branch: string, goal: string, extra: string) =>
      `Seat: Builder — ${seats.builder.label}\nBar: ${payload.project} = ${payload.bar}\n` +
      `Isolated worktree: ${where} (branch ${branch})\n\n` +
      `Edit files ONLY inside ${where}. Do not touch main directly.\n\n` +
      `Goal:\n${goal}` +
      ownerIntentBlock +
      `\nApproved plan:\n${planText}\n\n` +
      extra +
      `Address these intent-check notes and run all verification checks:\n` +
      intentNotes.join("\n");

    // The Plane work item moves to In Progress once the build is about to start, before either build path. The call is async and fail-open: the step records
    // that it ran, and a failure is a log row, never a reason to end the run.
    const planeItem = payload.planeItem?.trim() ?? "";
    if (planeItem) {
      yield* step(
        "plane-in-progress",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          const res = yield* Effect.promise(() =>
            transitionPlaneItem(runCommand, { bin: planeItemBin(process.env.CHANGE_PLANE_ITEM_BIN), item: planeItem, state: "In Progress" }),
          );
          appendStageLog(payload.name, "plane-in-progress", res.ok ? "moved" : `failed:${res.detail}`, Date.now() - t0);
          return { ok: res.ok };
        }),
      );
    }

    let implSummary = "";
    if (!useSlices) {
      const impl = yield* agent("implement", {
        project: payload.project,
        model: modelOf(seats.builder),
        title: `Implement: ${payload.name}`,
        workspace: { type: "existing_worktree", worktreePath: workDir, branch: wt.branch },
        brief: builderBrief(workDir, wt.branch, payload.goal, ""),
        timeout: "30 minutes",
      });
      implSummary = String(impl?.value ?? "");
    } else {
      // One isolated worktree per slice, branched from the run's branch. Any failure here removes what was made and ends the run.
      const prep = yield* step(
        "prepare-slices",
        { returns: SliceRunsJson },
        Effect.gen(function* () {
          const t0 = Date.now();
          const made: SliceRun[] = [];
          const stamp = Date.now();
          try {
            sliceSpecs.forEach((spec, i) => {
              const key = sliceKey(i, spec.name);
              const run: SliceRun = {
                key,
                name: spec.name,
                goal: spec.goal,
                branch: `${wt.branch}-slice-${key}`,
                worktreePath: path.join(os.tmpdir(), `t3-change-slice-${slugify(payload.name)}-${key}-${stamp}`),
              };
              git(workDir, ["worktree", "add", "-b", run.branch, run.worktreePath, wt.branch]);
              made.push(run);
            });
          } catch (err) {
            removeSliceWorktrees(workDir, made, true);
            appendStageLog(payload.name, "prepare-slices", "failed", Date.now() - t0);
            appendStageLog(payload.name, "end", "slice-worktree-failed");
            return { ok: false, detail: String(err).slice(0, 240), json: "" };
          }
          appendStageLog(payload.name, "prepare-slices", `created:${made.length}`, Date.now() - t0);
          return { ok: true, detail: `${made.length} slices`, json: JSON.stringify(made) };
        }),
      );
      if (!prep.ok) {
        return yield* finish(payload, {
          name: payload.name,
          outcome: "slice-worktree-failed",
          worktreePath: workDir,
          branch: wt.branch,
          summary: prep.detail,
        });
      }
      const sliceRuns = JSON.parse(prep.json) as SliceRun[];
      const others = (self: SliceRun) =>
        sliceRuns.filter((o) => o.key !== self.key).map((o) => `- ${o.name}: ${o.goal}`).join("\n");
      const replies = yield* runAll<string>(
        payload,
        sliceRuns.map((sl) =>
          Effect.gen(function* () {
            const res = yield* agent(`implement-slice-${sl.key}`, {
              project: payload.project,
              model: modelOf(seats.builder),
              title: `Implement slice ${sl.name}: ${payload.name}`,
              workspace: { type: "existing_worktree", worktreePath: sl.worktreePath, branch: sl.branch },
              brief: builderBrief(
                sl.worktreePath,
                sl.branch,
                `${payload.goal}\n\nYour slice: ${sl.name}\n${sl.goal}`,
                `You build ONE slice of this change; other slices are built at the same time in their own worktrees, so stay inside your slice and do not edit what they own:\n${others(sl)}\n` +
                  `Commit your finished work on branch ${sl.branch}; the run merges the slice branches afterwards and a conflict ends the run.\n\n`,
              ),
              timeout: "30 minutes",
            });
            return `${sl.name}: ${String(res?.value ?? "").slice(0, 120)}`;
          }),
        ),
      );
      implSummary = replies.join("; ");
      yield* step(
        "log-implement-slices",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendStageLog(payload.name, "implement-slices", "completed", Date.now() - implMark.startedAtMs);
          return { ok: true };
        }),
      );

      // Merge every slice back into the run's branch, in the order given, in two passes. Pass 1 commits whatever each builder left uncommitted, on every slice, before any merge can fail,
      // so a conflict never leaves work that exists only in a worktree. Pass 2 merges. A conflict (or a failed commit) aborts the merge, removes only the worktrees whose work is committed
      // (the branches all stay, so no work is lost) and ends the run.
      const merged = yield* step(
        "merge-slices",
        { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          const committed: SliceRun[] = [];
          let failure = "";
          for (const sl of sliceRuns) {
            try {
              if (git(sl.worktreePath, ["status", "--porcelain"]).trim()) {
                git(sl.worktreePath, ["add", "-A"]);
                git(sl.worktreePath, ["commit", "-m", `slice ${sl.name}: builder changes left uncommitted`]);
              }
              committed.push(sl);
            } catch (err) {
              failure ||= `could not commit slice ${sl.name}: ${gitErrorText(err)} (its worktree ${sl.worktreePath} is kept)`;
            }
          }
          if (!failure) {
            try {
              for (const sl of sliceRuns) {
                git(workDir, ["merge", "--no-ff", "-m", `Merge slice ${sl.name}`, sl.branch], 60_000);
              }
            } catch (err) {
              failure = gitErrorText(err);
              try {
                git(workDir, ["merge", "--abort"]);
              } catch {
                // no merge in progress
              }
            }
          }
          if (failure) {
            removeSliceWorktrees(workDir, committed, false);
            appendStageLog(payload.name, "merge-slices", "slice-merge-conflict", Date.now() - t0);
            appendStageLog(payload.name, "end", "slice-merge-conflict");
            const branches = sliceRuns.map((s) => s.branch).join(", ");
            return { ok: false, detail: `${failure.slice(0, 400)} (slice branches kept: ${branches})` };
          }
          removeSliceWorktrees(workDir, sliceRuns, true);
          appendStageLog(payload.name, "merge-slices", "merged", Date.now() - t0);
          return { ok: true, detail: `merged ${sliceRuns.length} slices` };
        }),
      );
      if (!merged.ok) {
        return yield* finish(payload, {
          name: payload.name,
          outcome: "slice-merge-conflict",
          worktreePath: workDir,
          branch: wt.branch,
          summary: merged.detail,
        });
      }
    }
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
      return yield* finish(payload, {
        name: payload.name,
        outcome: "verify-failed",
        worktreePath: workDir,
        branch: wt.branch,
        summary: verify.detail,
      });
    }

    // Fresh-context diff review by every configured reviewer, against Owner Intent verbatim. The change passes only if all of them say PASS.
    const reviewMark = yield* markStageStart("mark-review-start");
    const reviewPrompt =
      `Goal: ${payload.goal}\n` +
      ownerIntentBlock +
      `\nDiff stat in worktree ${workDir}:\n${verify.diffStat}\n\n` +
      `Inspect the git diff in ${workDir} against the goal, Owner Intent above, and design-principles.md. ` +
      `Do not edit files. Begin your reply with VERDICT: PASS or VERDICT: FAIL.`;

    const reviews = yield* runAll<{ name: string; text: string }>(
      payload,
      seats.reviewers.map((r) =>
        Effect.gen(function* () {
          const res = yield* agent(`diff-review-${r.name}`, {
            project: payload.project,
            model: modelOf(r),
            title: `Diff review (${r.name}): ${payload.name}`,
            brief: `Seat: Reviewer — ${r.label}\nBar: ${payload.project} = ${payload.bar}\n\n${reviewPrompt}`,
            timeout: "15 minutes",
          });
          return { name: r.name, text: String(res?.value ?? "").trim() };
        }),
      ),
    );
    const allPassed = reviews.every((r) => /^VERDICT:\s*PASS\b/im.test(r.text));
    const finalOutcome = allPassed ? "completed" : "review-failed";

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
      `Impl: ${implSummary.slice(0, 180)} | ` +
      reviews.map((r) => `${r.name}: ${r.text.slice(0, 180)}`).join(" | ");
    return yield* finish(payload, { name: payload.name, outcome: finalOutcome, worktreePath: workDir, branch: wt.branch, summary });
  }),
);
