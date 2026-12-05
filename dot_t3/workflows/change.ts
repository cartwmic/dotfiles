// Native T3 workflow: change lifecycle (M6, hardened in F1.0, seat models from seats/models.json in F1.2, locks added in Phase 3 slice 1a).
// Order: seat models -> vouch lock -> comment-sync -> explore -> intent gate (agent-check, every configured reviewer, one auto-revise, then the owner) -> readable intent artifact -> approval (shared) -> isolated worktree -> Plane -> implement
//        -> loop { commit -> proof -> dropped-asks check-in by fresh readers -> verify -> dual diff review -> bounded fix } -> change record.
// Models come from ~/.local/share/agent-harness/seats/models.json: no model id is written in this file. A missing or invalid file fails the run closed before any agent starts.
// When `notifyThreadId` is set, every way the run can end sends one short notice to that thread; a failed notice never changes the run's outcome.
// Reviewers of one stage run in parallel (payload `parallel: false` is the one-line way back to one after another). With `slices` of two or more, each slice is built in its own
// git worktree at the same time and merged back into the run's branch by a journaled step that fails closed on a conflict (outcome `slice-merge-conflict`); with none or one, a single builder works in the run's worktree.
// Fail closed: `ownerIntentFile` must pass `vouch verify` at sign-off (a lowered pass is not one) before anything runs, again after the owner approves, and again before the record is written (`vouch-failed`, `intent-mismatch`);
// `commentSync` targets (pr, shartifact) and every shartifact this run publishes must have no unread owner comment at the start and before the record (`comments-unread`, `comment-sync-failed`);
// a payload that still carries `commentSync.planePage` ends the run (`bad-payload`): Plane Pages are retired, shartifacts is the only artifact surface;
// a `planeItem` that cannot move to In Progress ends the run (`plane-failed`); `agent-check intent` refusing the plan ends it (`intent-blocked`); a reviewer that fails or gives no verdict on the plan gets one auto-revise, then the owner is asked (`intent-failed`).
// The dropped-asks check-in runs after the build and before verify: fresh reviewers audit the diff against every ask in the owner intent; a gap pauses on an ask (fix, sign-off with a reason, or abort); `checkin-failed` ends it.
// A fix round (a check-in fix or a failed review) is capped at 2 per run. Only a run that completes writes a change record to $XDG_STATE_HOME/agent-ops/change-records/<slug>.json, which `merge-gate` requires.
// Lock 3: when the caller names `closeoutFile`, it must pass `vouch verify` at sign-off after `vouch-recheck-final` (`vouch-failed`), is then published with `shartifact-publish --sign-off` (`shartifact-publish-failed` ends the
// run: no draft fallback for a sign-off), watched with `comment-sync watch --shartifact`, and checked in `comment-sync-final`. The change record holds `closeoutFile`, `closeoutShartifactId` and `intentShartifactId`.
// The intent review is published as a draft (`shartifact-publish --draft`) and watched; a failed publish keeps the local file and is logged `publish: failed:<reason>` on the `intent-artifact` stage row of workflows.jsonl.
// CHANGE_VOUCH_BIN, CHANGE_COMMENT_SYNC_BIN, CHANGE_AGENT_CHECK_BIN, CHANGE_PLANE_ITEM_BIN and CHANGE_SHARTIFACT_BIN override the binaries.
// CHANGE_SHARTIFACT_TIMEOUT_MS (default 60000) caps one publish.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as crypto from "node:crypto";
import { execFileSync } from "node:child_process";
import { URL } from "node:url";
import { loadSeatModels, modelOf } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import type { SeatModels } from "../../.local/share/agent-harness/seats/load-seat-models.ts";
import { agentCheckBin, isIntentRefusal, parseCheckin, parseVerdict, runAgentCheckIntent, runCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { planeItemBin, transitionPlaneItem } from "../../.local/share/agent-harness/workflow_clients/plane-item.ts";

const { workflow, step, agent, ask } = T3;

const LOG_PATH = path.join(
  process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"),
  "agent-ops",
  "workflows.jsonl",
);

// Artifacts go to shartifacts and nowhere else (Plane is Work Items & Boards only). `shartifact-publish` is the one publisher: it prints the artifact id on the first line and its URL on the second.
// change.ts never classifies a title as sign-off or not: it calls the publisher with `--draft` (the machine-written intent review, which cannot be vouched) or `--sign-off FILE` (the vouched closeout).
function shartifactBin(): string {
  return process.env.CHANGE_SHARTIFACT_BIN || path.join(os.homedir(), ".local/bin/shartifact-publish");
}
function shartifactTimeoutMs(): number {
  const n = Number(process.env.CHANGE_SHARTIFACT_TIMEOUT_MS);
  return Number.isFinite(n) && n > 0 ? n : 60_000;
}
const SHARTIFACT_ID = /^[A-Za-z0-9_-]{1,64}$/;
interface Published {
  id: string;
  url: string;
  status: string; // "published", or the reason: no-binary, timeout-or-start-failed, exit-<n>, no-id, bad-url, error
}
/** Publishes `file` with shartifact-publish and watches the new artifact for owner comments. Never throws. A failure comes back as no id plus the reason. */
async function publishShartifact(args: string[]): Promise<Published> {
  try {
    const bin = shartifactBin();
    if (!fs.existsSync(bin)) return { id: "", url: "", status: "no-binary" };
    const res = await runCommand(bin, args, { timeout: shartifactTimeoutMs() });
    if (res.code === null) return { id: "", url: "", status: "timeout-or-start-failed" };
    if (res.code !== 0) return { id: "", url: "", status: `exit-${res.code}` };
    const lines = res.stdout.split("\n").map((l) => l.trim()).filter(Boolean);
    const id = lines[0] ?? "";
    if (!SHARTIFACT_ID.test(id)) return { id: "", url: "", status: "no-id" };
    const url = lines[1] ?? "";
    try {
      const parsed = new URL(url);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return { id: "", url: "", status: "bad-url" };
    } catch {
      return { id: "", url: "", status: "bad-url" };
    }
    return { id, url, status: "published" };
  } catch {
    return { id: "", url: "", status: "error" };
  }
}
/** `comment-sync watch --shartifact ID`: the artifact is "commentable inline on shartifacts" and the owner's comments reach the agent. Best effort: the final comment gate still checks the id. */
/** `cwd` is the repo or worktree the run works in: `comment-sync` keys the watch by the git toplevel of its working folder, and the turn-start inject looks it up by the agent's folder. Under the T3 daemon the process folder is neither. */
async function watchShartifact(id: string, cwd: string): Promise<string> {
  try {
    const res = await runCommand(commentSyncBin(), ["watch", "--shartifact", id], { timeout: 60_000, cwd });
    return res.code === 0 ? "watching" : `watch-exit-${res.code === null ? "timeout" : res.code}`;
  } catch {
    return "watch-error";
  }
}

function appendStageLog(runName: string, stage: string, outcome: string, durationMs?: number, extra?: Record<string, unknown>): void {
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
  if (extra) Object.assign(row, extra);
  fs.appendFileSync(LOG_PATH, JSON.stringify(row) + "\n", "utf8");
}

function slugify(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "run";
}

const sha256Text = (text: string) => crypto.createHash("sha256").update(text).digest("hex");
const vouchBin = () => process.env.CHANGE_VOUCH_BIN || path.join(os.homedir(), ".local/bin/vouch");
const commentSyncBin = () => process.env.CHANGE_COMMENT_SYNC_BIN || path.join(os.homedir(), ".local/bin/comment-sync");
const MAX_FIX_ROUNDS = 2;

function changeRecordPath(name: string): string {
  return path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local/state"), "agent-ops", "change-records", `${slugify(name)}.json`);
}

/** A pass is exit 0 AND the words of a pass at sign-off: `vouch lower FILE read-only` is exit 0 too ("let out at a lowered level"), and is not a sign-off. */
async function verifyVouchSignOff(file: string): Promise<boolean> {
  const v = await runCommand(vouchBin(), ["verify", file], { timeout: 60_000 });
  return v.code === 0 && v.stdout.trim() === `${file}: passed at level sign-off`;
}

/** `comment-sync check` on every target the caller named. 0 clean, 1 unread owner comments, anything else (2 bad arguments, 3 unreadable, no binary) a failure. */
async function checkComments(cs: { pr?: string; shartifacts: string[] }): Promise<{ code: number; detail: string }> {
  const targets: string[][] = [];
  if (cs.pr?.trim()) targets.push(["--pr", cs.pr.trim()]);
  for (const id of cs.shartifacts) if (id.trim()) targets.push(["--shartifact", id.trim()]);
  let code = 0;
  const detail: string[] = [];
  for (const t of targets) {
    const res = await runCommand(commentSyncBin(), ["check", ...t], { timeout: 120_000 });
    const c = res.code === null ? 3 : res.code;
    if (c !== 0) detail.push(res.stdout.trim().slice(0, 300) || `comment-sync ${t.join(" ")} exit ${c}`);
    if (c >= 2 || (c === 1 && code === 0)) code = Math.max(code, c);
  }
  return { code, detail: detail.join("\n") };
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
    const notifyMark = yield* markStageStart("mark-notify-start");
    const sent = yield* agent.try("notify-coordinator", {
      thread: { threadId },
      brief:
        `Change run "${payload.name}" ended: ${result.outcome}.\n` +
        `Branch: ${result.branch || "(none)"}\nWorktree: ${result.worktreePath || "(none)"}\n` +
        `Summary: ${result.summary.slice(0, 600)}\n\nReply with one line that you have noted it.`,
      // The coordinator can be mid-turn for several minutes. 2 minutes failed 10 of 11 notices in workflows.jsonl (all 120-122 s), so wait 10 minutes, as the intent-check reviewers do (the build stages wait 15 to 30).
      timeout: "10 minutes",
    });
    yield* step(
      "log-notify",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        const sentOk = sent.outcome === "done";
        appendStageLog(payload.name, "notify", sentOk ? "sent" : "notify-failed", Date.now() - notifyMark.startedAtMs, sentOk ? undefined : { detail: String((sent as { reason?: unknown }).reason ?? "").slice(0, 300) });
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
      ownerIntentFile: Schema.optionalKey(Schema.String),
      closeoutFile: Schema.optionalKey(Schema.String),
      commentSync: Schema.optionalKey(
        Schema.Struct({
          pr: Schema.optionalKey(Schema.String),
          shartifact: Schema.optionalKey(Schema.String),
          planePage: Schema.optionalKey(Schema.String), // retired: kept only so the body can refuse it (`bad-payload`) instead of the decoder dropping it unseen
        }),
      ),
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
    ownerIntentFile?: string;
    closeoutFile?: string;
    commentSync?: { pr?: string; shartifact?: string; planePage?: string };
    planeItem?: string;
    branch?: string;
    verifyCommand?: string;
    notifyThreadId?: string;
    parallel?: boolean;
    slices?: SliceSpec[];
  }) {
    const repoPath = payload.projectPath || payload.project;

    // Plane Pages are retired. A payload that still names one fails closed: silently dropping the target would let the run go on without the comments the caller wanted checked.
    if (payload.commentSync && "planePage" in payload.commentSync) {
      yield* step(
        "log-bad-payload",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendStageLog(payload.name, "end", "bad-payload", undefined, { detail: "commentSync.planePage is retired" });
          return { ok: true };
        }),
      );
      return yield* finish(payload, {
        name: payload.name,
        outcome: "bad-payload",
        worktreePath: "",
        branch: "",
        summary: "commentSync.planePage is retired: Plane Pages are gone and shartifacts is the only artifact surface. Name the artifact in commentSync.shartifact instead.",
      });
    }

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

    // Every way a run can end after this point goes through here: the end row is logged in a step of its own, then the notice goes out.
    const endWith = (outcome: string, summary: string, worktreePath = "", branch = "") =>
      Effect.gen(function* () {
        yield* step(
          `log-end-${outcome}`,
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendStageLog(payload.name, "end", outcome, undefined, summary ? { detail: summary.slice(0, 300) } : undefined);
            return { ok: true };
          }),
        );
        return yield* finish(payload, { name: payload.name, outcome, worktreePath, branch, summary });
      });

    // The vouch lock. When the caller names `ownerIntentFile`, that file must pass `vouch verify` at sign-off, and its text IS the owner intent (a different `ownerIntent` in the payload ends the run).
    // The same file is checked again after the owner approves and before the record is written; an edit anywhere in between ends the run.
    const vouchFile = payload.ownerIntentFile?.trim() ?? "";
    // `~/` is expanded before every vouch call: `vouch verify` echoes its argument verbatim and the pass words are compared against the same string.
    const closeoutRaw = payload.closeoutFile?.trim() ?? "";
    const closeoutFile = closeoutRaw.startsWith("~/") ? path.join(os.homedir(), closeoutRaw.slice(2)) : closeoutRaw ? path.resolve(repoPath, closeoutRaw) : "";
    let ownerIntentText = payload.ownerIntent?.trim() ?? "";
    let intentSha = "";
    if (vouchFile) {
      const lock = yield* step(
        "vouch-lock",
        { returns: Schema.Struct({ ok: Schema.Boolean, outcome: Schema.String, detail: Schema.String, text: Schema.String, sha: Schema.String }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          return yield* Effect.promise(async () => {
            const no = (outcome: string, detail: string) => {
              appendStageLog(payload.name, "vouch-lock", outcome, Date.now() - t0);
              return { ok: false, outcome, detail, text: "", sha: "" };
            };
            let text: string;
            try {
              text = await fs.promises.readFile(vouchFile, "utf8");
            } catch {
              return no("vouch-failed", `owner intent file unreadable: ${vouchFile}`);
            }
            if (!(await verifyVouchSignOff(vouchFile))) return no("vouch-failed", `${vouchFile} does not pass vouch verify at level sign-off`);
            if (ownerIntentText && ownerIntentText !== text.trim()) return no("intent-mismatch", "payload ownerIntent differs from ownerIntentFile: the vouched bytes are not what the agents would see");
            appendStageLog(payload.name, "vouch-lock", "passed", Date.now() - t0);
            return { ok: true, outcome: "passed", detail: "vouched", text, sha: sha256Text(text) };
          });
        }),
      );
      if (!lock.ok) return yield* endWith(lock.outcome, lock.detail);
      ownerIntentText = lock.text.trim();
      intentSha = lock.sha;
    }
    const ownerIntentBlock = ownerIntentText
      ? `\n\n## Owner Intent (verbatim — takes precedence)\n${ownerIntentText}\n`
      : "";

    // Unread owner comments stop the run before it starts and again before the record: the caller reads them, acks them and reruns.
    // Every shartifact this run watches, in order: the caller's own, then the intent review and the closeout this run publishes (a caller's id is never overwritten). A run with no caller
    // `commentSync` still checks the artifacts it published. The array is rebuilt the same way on a replay, because the ids come back from journaled steps.
    const csPr = payload.commentSync?.pr?.trim() ?? "";
    const shartifactIds: string[] = [];
    const addShartifactId = (id: string) => {
      if (id && !shartifactIds.includes(id)) shartifactIds.push(id);
    };
    addShartifactId(payload.commentSync?.shartifact?.trim() ?? "");
    const hasCommentTargets = () => Boolean(csPr || shartifactIds.length > 0);
    const commentGate = (stepName: string) =>
      Effect.gen(function* () {
        const res = yield* step(
          stepName,
          { returns: Schema.Struct({ code: Schema.Number, detail: Schema.String }) },
          Effect.gen(function* () {
            const t0 = Date.now();
            const out = yield* Effect.promise(() => checkComments({ pr: csPr, shartifacts: [...shartifactIds] }));
            appendStageLog(payload.name, stepName, out.code === 0 ? "clean" : out.code === 1 ? "unread" : "failed", Date.now() - t0);
            return out;
          }),
        );
        return res;
      });
    if (hasCommentTargets()) {
      const cs = yield* commentGate("comment-sync-start");
      if (cs.code === 1) return yield* endWith("comments-unread", `Unread owner comments: read and ack them, then rerun.\n${cs.detail}`);
      if (cs.code !== 0) return yield* endWith("comment-sync-failed", `comment-sync could not check the comments: ${cs.detail}`);
    }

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
    yield* step(
      "log-explore",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendStageLog(payload.name, "explore-and-intent", "completed", Date.now() - exploreMark.startedAtMs);
        return { ok: true };
      }),
    );

    // The intent gate. `agent-check intent` (one cheap decision-model call, only when there is an owner intent) and every configured reviewer judge the plan against the Owner Intent.
    // `blocked` (or a repeat refusal) ends the run. A reviewer that does not say PASS, or `agent-check` in `count` mode flagging a drop, gets ONE auto-revise by the planner and a second look;
    // blockers that remain are put to the owner (override with a reason, or stop). The one fail-open left is `agent-check` itself erroring (a timeout, no binary): it is logged and noted, because it times out often.
    let planText = String(plan?.value ?? "").trim();
    const intentNotes: string[] = [];
    interface IntentReply {
      name: string;
      verdict: string;
      text: string;
    }
    const intentRounds: Array<{ label: string; agentCheck: string; replies: IntentReply[] }> = [];
    const gateHistory: string[] = [];
    let intentOverride: { reason: string } | null = null;

    const intentCheckPrompt = (forPlan: string) =>
      `Review this plan against the goal (${payload.goal}) and Owner Intent below for missing requirements, edge cases, and weak checks:\n` +
      ownerIntentBlock +
      `\n## Proposed Plan\n${forPlan}\n\n` +
      `Begin your reply with VERDICT: PASS or VERDICT: NEEDS REVISION, then your findings.`;
    const intentReviewers = (suffix: string, forPlan: string) =>
      runAll<IntentReply>(
        payload,
        seats.reviewers.map((r) =>
          Effect.gen(function* () {
            const res = yield* agent(`intent-check-${r.name}${suffix}`, {
              project: payload.project,
              model: modelOf(r),
              title: `Intent check (${r.name}): ${payload.name}`,
              brief: `Seat: Reviewer — ${r.label}\nBar: ${payload.project} = ${payload.bar}\n\n${intentCheckPrompt(forPlan)}`,
              timeout: "10 minutes",
            });
            const text = String(res?.value ?? "").trim();
            // The whole reply is parsed; only the note given to the builder is cut short.
            return { name: r.name, verdict: parseVerdict(text), text };
          }),
        ),
      );
    // What stops the plan: agent-check flagging a drop, or any reviewer that did not say PASS (a FAIL, NEEDS REVISION, or no verdict at all).
    const blockersOf = (agentCheck: string, replies: IntentReply[]) => [
      ...(agentCheck === "warn" ? ["agent-check intent flagged a possible drop of the Owner Intent"] : []),
      ...replies.filter((r) => r.verdict !== "pass").map((r) => `${r.name}: ${r.verdict === "unknown" ? "no VERDICT line" : "did not pass the plan"}`),
    ];

    let agentCheckOutcome = "not-run";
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
              turnKey: `change:${payload.name}:${Date.now()}`,
            }),
          );
          appendStageLog(payload.name, "check-intent", res.outcome, Date.now() - t0);
          return { outcome: res.outcome, detail: res.detail };
        }),
      );
      agentCheckOutcome = agentCheck.outcome;
      if (isIntentRefusal(agentCheck)) {
        return yield* endWith("intent-blocked", `agent-check intent refused the plan (${agentCheck.outcome}: ${agentCheck.detail}): it dropped part of the Owner Intent.`);
      }
      if (agentCheck.outcome === "warn") {
        intentNotes.push(`agent-check intent: warn (${agentCheck.detail}): the plan may have dropped part of the Owner Intent`);
      } else if (agentCheck.outcome === "error") {
        intentNotes.push(`agent-check intent: error (${agentCheck.detail}): the check could not run; it was let through and logged`);
      }
    }

    // Fresh-context intent check by every configured reviewer, against Owner Intent verbatim.
    const intentCheckMark = yield* markStageStart("mark-intent-check-start");
    const firstReplies = yield* intentReviewers("", planText);
    intentRounds.push({ label: "round 0", agentCheck: agentCheckOutcome, replies: firstReplies });
    yield* step(
      "log-intent-check",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendStageLog(payload.name, "intent-check", "completed", Date.now() - intentCheckMark.startedAtMs);
        return { ok: true };
      }),
    );

    let blockers = blockersOf(agentCheckOutcome, firstReplies);
    if (blockers.length > 0) {
      // One auto-revise: the planner gets the findings, the same checks run again on the revised plan (new turn key, new agent names).
      const findings = firstReplies.map((r) => `### ${r.name} (${r.verdict})\n${r.text}`).join("\n\n");
      const revised = yield* agent("revise-plan-r1", {
        project: payload.project,
        model: modelOf(seats.planner),
        title: `Revise plan: ${payload.name}`,
        brief:
          `Seat: Planner — ${seats.planner.label}\nBar: ${payload.project} = ${payload.bar}\nLocal repo path: ${repoPath}\n\n` +
          `Your plan for the goal below was judged against the Owner Intent and did not pass. Fix every finding and reply with the full revised plan only.\n\nGoal:\n${payload.goal}` +
          ownerIntentBlock +
          `\n## Current plan\n${planText}\n\n## Blockers\n${blockers.join("\n")}\n\n## Reviewer findings\n${findings}`,
        timeout: "15 minutes",
      });
      const revisedText = String(revised?.value ?? "").trim();
      if (revisedText) planText = revisedText;
      gateHistory.push(`Auto-revise ran once because: ${blockers.join("; ")}`);
      let secondCheck = "not-run";
      if (ownerIntentText) {
        const again = yield* step(
          "check-intent-r1",
          { returns: Schema.Struct({ outcome: Schema.String, detail: Schema.String }) },
          Effect.gen(function* () {
            const t0 = Date.now();
            const res = yield* Effect.promise(() =>
              runAgentCheckIntent({
                bin: agentCheckBin(process.env.CHANGE_AGENT_CHECK_BIN),
                ownerIntent: ownerIntentText,
                asks: payload.goal,
                delivered: planText,
                turnKey: `change:${payload.name}:r1:${Date.now()}`,
              }),
            );
            appendStageLog(payload.name, "check-intent-r1", res.outcome, Date.now() - t0);
            return { outcome: res.outcome, detail: res.detail };
          }),
        );
        secondCheck = again.outcome;
        if (again.outcome === "blocked" || (again.outcome === "warn" && again.detail === "let-through")) {
          return yield* endWith("intent-blocked", `agent-check intent refused the revised plan (${again.outcome}: ${again.detail}).`);
        }
        if (again.outcome === "error") intentNotes.push(`agent-check intent (revised plan): error (${again.detail}): the check could not run; it was let through and logged`);
      }
      const secondReplies = yield* intentReviewers("-r1", planText);
      intentRounds.push({ label: "round 1 (revised plan)", agentCheck: secondCheck, replies: secondReplies });
      agentCheckOutcome = secondCheck;
      blockers = blockersOf(secondCheck, secondReplies);
    }
    const lastRound = intentRounds[intentRounds.length - 1];
    intentNotes.push(...lastRound.replies.map((r) => `${r.name}: ${r.text.slice(0, 1500)}`));

    // The readable artifact: the plan and every finding, in full, at an absolute path the owner can open. The approval and the blocker question both name it.
    const artifact = yield* step(
      "write-intent-artifact",
      { returns: Schema.Struct({ path: Schema.String, url: Schema.String, id: Schema.String }) },
      Effect.gen(function* () {
        const file = path.join(os.tmpdir(), `t3-change-${slugify(payload.name)}-intent.md`);
        const lines = [
          `# Intent review: ${payload.name}`,
          "",
          `Goal: ${payload.goal}`,
          `Bar: ${payload.project} = ${payload.bar}`,
          `Owner intent sha256: ${intentSha || (ownerIntentText ? sha256Text(ownerIntentText) : "(none)")}${vouchFile ? ` (file ${vouchFile}, vouched at sign-off)` : ""}`,
          `Blockers left: ${blockers.length === 0 ? "none" : blockers.join("; ")}`,
          ...gateHistory.map((h) => `History: ${h}`),
          "",
          "## Plan" + (intentRounds.length > 1 ? " (revised)" : ""),
          "",
          planText,
          "",
          ...intentRounds.flatMap((rd) => [
            `## Reviews: ${rd.label} (agent-check intent: ${rd.agentCheck})`,
            "",
            ...rd.replies.flatMap((r) => [`### ${r.name}: ${r.verdict.toUpperCase()}`, "", r.text, ""]),
          ]),
        ];
        fs.writeFileSync(file, lines.join("\n") + "\n", "utf8");
        const t0 = Date.now();
        // Machine-written for each run and never vouched, so it is a draft: the publisher adds `[DRAFT]` to the title and checks nothing. A failure keeps the local file.
        const page = yield* Effect.promise(() => publishShartifact(["--title", `Intent review: ${payload.name}`, "--draft", file]));
        const watch = page.id ? yield* Effect.promise(() => watchShartifact(page.id, repoPath)) : "";
        appendStageLog(payload.name, "intent-artifact", "written", Date.now() - t0, {
          path: file,
          publish: page.status === "published" ? "published" : `failed:${page.status}`,
          ...(watch ? { watch } : {}),
          ...(page.id ? { shartifact: page.id } : {}),
          ...(page.url ? { url: page.url } : {}),
        });
        return { path: file, url: page.url, id: page.id };
      }),
    );
    addShartifactId(artifact.id);
    intentNotes.push(`Full plan and review findings: ${artifact.path}${artifact.url ? ` (on shartifacts, commentable inline: ${artifact.url})` : ""}`);
    const reviewLinks = artifact.url ? { links: [{ label: "Intent review", url: artifact.url }] } : {};
    const reviewWhere = artifact.url ? `${artifact.url} (local copy: ${artifact.path})` : artifact.path;
    const verdictLine = lastRound.replies.map((r) => `${r.name} ${r.verdict.toUpperCase()}`).join(", ");

    if (blockers.length > 0) {
      const blockOpt = yield* ask("intent-blockers", {
        title: `The plan for "${payload.name}" still has ${blockers.length} blocker(s) after one revise: ${blockers.join("; ")}. Read ${reviewWhere} before you decide.`,
        ...reviewLinks,
        choices: [
          { value: "override", description: `Go on anyway; your reason is recorded in the log and the change record (findings: ${artifact.path})`, requireReason: true },
          { value: "stop", description: "Stop the run" },
        ],
      });
      const blockChoice = Option.isSome(blockOpt) ? blockOpt.value.choice : "timeout";
      const blockReason = Option.isSome(blockOpt) ? String(blockOpt.value.reason ?? blockOpt.value.note ?? "").trim() : "";
      if (blockChoice !== "override" || !blockReason) {
        yield* step(
          "log-intent-gate-failed",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendStageLog(payload.name, "intent-gate", `failed:${blockChoice}`);
            return { ok: true };
          }),
        );
        return yield* endWith("intent-failed", `The intent gate did not pass (${blockers.join("; ")}) and the owner did not override. Findings: ${artifact.path}`);
      }
      intentOverride = { reason: blockReason };
      yield* step(
        "log-intent-override",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          fs.appendFileSync(artifact.path, `\n## Owner override\n\nBlockers: ${blockers.join("; ")}\nReason: ${blockReason}\n`, "utf8");
          appendStageLog(payload.name, "intent-gate", "override", undefined, { blockers: blockers.length, reason: blockReason.slice(0, 200) });
          return { ok: true };
        }),
      );
      intentNotes.push(`The owner overrode the intent gate (${blockers.join("; ")}): ${blockReason}`);
    } else {
      yield* step(
        "log-intent-gate",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendStageLog(payload.name, "intent-gate", intentRounds.length > 1 ? "passed-after-revise" : "passed");
          return { ok: true };
        }),
      );
    }

    if (payload.bar === "shared") {
      const approvalMark = yield* markStageStart("mark-approval-start");
      const approvalOpt = yield* ask("approve-intent", {
        title:
          `Approve shared-bar intent for "${payload.name}"? Read the plan and reviewer findings first: ${reviewWhere} — ` +
          `reviewers: ${verdictLine}; agent-check intent: ${agentCheckOutcome}; blockers: ${blockers.length}${intentOverride ? " (you overrode them)" : ""}.`,
        ...reviewLinks,
        choices: [
          { value: "approve", description: `Intent looks good — proceed to implementation (full text: ${artifact.path})` },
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

    // The owner may have edited the intent file while the approval was open: it must still be the same vouched bytes before anything is built.
    const vouchRecheck = (stepName: string) =>
      Effect.gen(function* () {
        const res = yield* step(
          stepName,
          { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String }) },
          Effect.gen(function* () {
            const t0 = Date.now();
            const out = yield* Effect.promise(async () => {
              let text = "";
              try {
                text = await fs.promises.readFile(vouchFile, "utf8");
              } catch {
                return { ok: false, detail: "owner intent file unreadable" };
              }
              if (sha256Text(text) !== intentSha) return { ok: false, detail: "owner intent file changed since the run started" };
              if (!(await verifyVouchSignOff(vouchFile))) return { ok: false, detail: "owner intent file no longer passes vouch verify at sign-off" };
              return { ok: true, detail: "vouched and unchanged" };
            });
            appendStageLog(payload.name, stepName, out.ok ? "ok" : "failed", Date.now() - t0, out.ok ? undefined : { detail: out.detail });
            return out;
          }),
        );
        return res;
      });
    if (vouchFile) {
      const again = yield* vouchRecheck("vouch-recheck-approval");
      if (!again.ok) return yield* endWith("vouch-failed", again.detail);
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
          baseSha: Schema.String,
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
          return { ok: false, worktreePath: "", branch, detail: `not a git repo: ${repoPath}`, baseSha: "" };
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
          // Every later diff is against this commit, not against origin/main: a repo may have no such ref, and main moves under a long run.
          const baseSha = execFileSync("git", ["-C", worktreePath, "rev-parse", "HEAD"], { encoding: "utf8", timeout: 10_000 }).trim();
          return { ok: true, worktreePath, branch, detail: `created from ${baseRef}`, baseSha };
        } catch (err) {
          appendStageLog(payload.name, "prepare-worktree", "failed", Date.now() - t0);
          appendStageLog(payload.name, "end", "worktree-failed");
          return { ok: false, worktreePath: "", branch, detail: String(err).slice(0, 240), baseSha: "" };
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

    // The Plane work item moves to In Progress once the build is about to start, before either build path. The call is async. It fails closed: when the item cannot be moved
    // the run ends as plane-failed before any builder starts, and the worktree is kept and reported.
    const planeItem = payload.planeItem?.trim() ?? "";
    if (planeItem) {
      const moved = yield* step(
        "plane-in-progress",
        { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          const res = yield* Effect.promise(() =>
            transitionPlaneItem(runCommand, { bin: planeItemBin(process.env.CHANGE_PLANE_ITEM_BIN), item: planeItem, state: "In Progress" }),
          );
          appendStageLog(payload.name, "plane-in-progress", res.ok ? "moved" : `failed:${res.detail}`, Date.now() - t0);
          return { ok: res.ok, detail: res.detail };
        }),
      );
      if (!moved.ok) {
        return yield* endWith("plane-failed", `Plane item ${planeItem} could not be moved to In Progress (${moved.detail}); nothing was built. Worktree kept: ${workDir}`, workDir, wt.branch);
      }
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

    // The proof loop. Each pass: commit what the builder left, capture the proof, run the dropped-asks check-in (when there is an owner intent and the head is one no check-in has covered),
    // verify, then the dual diff review. A check-in gap or a failed review may start one builder fix round; both kinds share one cap (MAX_FIX_ROUNDS), so a run never loops past it.
    // Names never collide: `fixRounds` only goes up and suffixes every re-run step (`-f<n>`), and `checkinSeq` only goes up and numbers every check-in (`checkin-c<seq>-<reviewer>`).
    const baseSha = wt.baseSha;
    const hasIntent = ownerIntentText !== "";
    let fixRounds = 0;
    let checkinSeq = 0;
    let lastCheckedHead = "";
    let checkin = { state: hasIntent ? "pending" : "not-applicable", head: "", reason: "" };
    let reviews: Array<{ name: string; verdict: string; text: string }> = [];
    let finalOutcome = "review-failed";
    let head = "";
    const fixAgent = (name: string, title: string, goal: string) =>
      agent(name, {
        project: payload.project,
        model: modelOf(seats.builder),
        title,
        workspace: { type: "existing_worktree", worktreePath: workDir, branch: wt.branch },
        brief: builderBrief(workDir, wt.branch, goal, ""),
        timeout: "30 minutes",
      });

    for (;;) {
      const sfx = fixRounds > 0 ? `-f${fixRounds}` : "";

      // A real commit, so `head` means something and the diff is `baseSha..HEAD`. Async: git runs without blocking the event loop.
      const committed = yield* step(
        `commit-work${sfx}`,
        { returns: Schema.Struct({ ok: Schema.Boolean, head: Schema.String, detail: Schema.String }) },
        Effect.gen(function* () {
          const t0 = Date.now();
          const out = yield* Effect.promise(async () => {
            const g = (args: string[]) => runCommand("git", ["-C", workDir, ...args], { timeout: 60_000 });
            const st = await g(["status", "--porcelain"]);
            if (st.code !== 0) return { ok: false, head: "", detail: `git status failed: ${st.stderr.slice(0, 200)}` };
            if (st.stdout.trim()) {
              const add = await g(["add", "-A"]);
              const commit = add.code === 0 ? await g(["commit", "-m", `change ${payload.name}: builder changes left uncommitted`]) : add;
              if (commit.code !== 0) return { ok: false, head: "", detail: `could not commit the builder's work: ${(commit.stderr || commit.stdout).slice(0, 200)}` };
            }
            const rev = await g(["rev-parse", "HEAD"]);
            return rev.code === 0 ? { ok: true, head: rev.stdout.trim(), detail: "" } : { ok: false, head: "", detail: "git rev-parse HEAD failed" };
          });
          appendStageLog(payload.name, `commit-work${sfx}`, out.ok ? "ok" : "failed", Date.now() - t0, out.ok ? { head: out.head } : { detail: out.detail });
          return out;
        }),
      );
      if (!committed.ok) return yield* endWith("commit-failed", committed.detail, workDir, wt.branch);
      head = committed.head;

      // The proof the check-in reads: the diff stat and what the verify command printed. Not a gate (verify-change below is); the reader judges it against the asks.
      const proof = yield* step(
        `capture-proof${sfx}`,
        { returns: Schema.Struct({ diffStat: Schema.String, code: Schema.Number, tail: Schema.String }) },
        Effect.gen(function* () {
          return yield* Effect.promise(async () => {
            const stat = await runCommand("git", ["-C", workDir, "diff", "--stat", `${baseSha}..HEAD`], { timeout: 30_000 });
            const diffStat = stat.code === 0 && stat.stdout.trim() ? stat.stdout.trim() : "(diff stat unavailable)";
            if (!payload.verifyCommand) return { diffStat, code: -1, tail: "(no verifyCommand was given: nothing ran)" };
            const out = await runCommand("sh", ["-c", payload.verifyCommand], { timeout: 120_000, cwd: workDir });
            return { diffStat, code: out.code === null ? -1 : out.code, tail: (out.stdout + out.stderr).slice(-4000) };
          });
        }),
      );

      // The dropped-asks check-in: fresh readers (every configured reviewer, never the builder) audit the real diff and proof against every ask and idea in the Owner Intent.
      // It runs again whenever the head is not one a check-in already passed or the owner signed off: a sign-off is never carried onto new code.
      if (hasIntent && head !== lastCheckedHead) {
        checkinSeq += 1;
        const c = checkinSeq;
        const checkinStart = Date.now();
        const checkinPrompt =
          `Dropped-asks check-in. You are a fresh reader: you did not write this code.\n\nGoal: ${payload.goal}\n` +
          ownerIntentBlock +
          `\n## Approved plan\n${planText}\n\n` +
          `## What was delivered\nWorktree: ${workDir} (branch ${wt.branch}), head ${head}, base ${baseSha}.\nRead the real diff: git -C ${workDir} diff ${baseSha}..HEAD\nDiff stat:\n${proof.diffStat}\n\n` +
          `## Proof (verify command exit ${proof.code}; last output)\n${proof.tail}\n\n` +
          `## Builder's report (do not trust it over the diff)\n${implSummary.slice(0, 1500)}\n\n` +
          `## Intent-gate notes\n${intentNotes.join("\n")}\n\n` +
          `Audit like this: first list every explicit ask (said outright) and every implicit ask or idea (implied, hinted or assumed) in the Owner Intent. Then, for each one, decide from the real diff and the proof whether it is done, dropped, half-wired or deviated, and cite file:line. Do not edit files.\n` +
          `Reply with VERDICT: PASS or VERDICT: GAPS on the first line, then one row per ask: ASK | explicit/implicit | done/dropped/half-wired/deviated | file:line. PASS only if every row is done.`;
        const checkinReplies = yield* runAll<{ name: string; text: string; pass: boolean; rows: number; gaps: number }>(
          payload,
          seats.reviewers.map((r) =>
            Effect.gen(function* () {
              const res = yield* agent(`checkin-c${c}-${r.name}`, {
                project: payload.project,
                model: modelOf(r),
                title: `Dropped-asks check-in (${r.name}): ${payload.name}`,
                brief: `Seat: Reviewer — ${r.label}\nBar: ${payload.project} = ${payload.bar}\n\n${checkinPrompt}`,
                timeout: "15 minutes",
              });
              const text = String(res?.value ?? "").trim();
              return { name: r.name, text, ...parseCheckin(text) };
            }),
          ),
        );
        const gapReplies = checkinReplies.filter((r) => !r.pass);
        yield* step(
          `log-checkin-c${c}`,
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            appendStageLog(payload.name, "checkin", gapReplies.length === 0 ? "passed" : "gaps", Date.now() - checkinStart, { seq: c, head, fix_rounds: fixRounds });
            return { ok: true };
          }),
        );
        if (gapReplies.length === 0) {
          checkin = { state: "passed", head, reason: "" };
          lastCheckedHead = head;
        } else {
          const gapText = gapReplies.map((r) => `${r.name}:\n${r.text}`).join("\n\n");
          const canFix = fixRounds < MAX_FIX_ROUNDS;
          const gapOpt = yield* ask(`checkin-gaps-c${c}`, {
            title:
              `The dropped-asks check-in found gaps in "${payload.name}" at ${head.slice(0, 12)} (${gapReplies.map((r) => `${r.name}: ${r.rows === 0 ? "no ask rows" : `${r.gaps} gap row(s)`}`).join("; ")}). ` +
              `Findings: ${gapText.slice(0, 1500)}`,
            choices: [
              ...(canFix ? [{ value: "fix", description: "A builder fixes the gaps, then a fresh check-in runs again" }] : []),
              { value: "sign-off", description: "Accept the gaps as intended; your reason is recorded and holds only for this commit", requireReason: true },
              { value: "abort", description: "Stop the run" },
            ],
          });
          const gapChoice = Option.isSome(gapOpt) ? gapOpt.value.choice : "timeout";
          const gapReason = Option.isSome(gapOpt) ? String(gapOpt.value.reason ?? gapOpt.value.note ?? "").trim() : "";
          if (gapChoice === "fix" && canFix) {
            const n = fixRounds + 1;
            const fixed = yield* fixAgent(`fix-gaps-f${n}`, `Fix check-in gaps: ${payload.name}`, `Fix the gaps the dropped-asks check-in found. Do not change what already passes.\n\n${gapText}`);
            fixRounds = n;
            implSummary += ` | fix ${n}: ${String(fixed?.value ?? "").slice(0, 120)}`;
            continue;
          }
          if (gapChoice === "sign-off" && gapReason) {
            checkin = { state: "signed-off", head, reason: gapReason };
            lastCheckedHead = head;
            yield* step(
              `log-checkin-signoff-c${c}`,
              { returns: Schema.Struct({ ok: Schema.Boolean }) },
              Effect.gen(function* () {
                appendStageLog(payload.name, "checkin", "signed-off", undefined, { seq: c, head, reason: gapReason.slice(0, 200) });
                return { ok: true };
              }),
            );
          } else {
            return yield* endWith("checkin-failed", `The dropped-asks check-in found gaps and the owner chose ${gapChoice}${gapChoice === "sign-off" ? " with no reason" : ""}.\n${gapText.slice(0, 600)}`, workDir, wt.branch);
          }
        }
      }

      const verify = yield* step(
        `verify-change${sfx}`,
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
            diffStat = execFileSync("git", ["-C", workDir, "diff", "--stat", `${baseSha}...HEAD`], {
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
      const reviewMark = yield* markStageStart(`mark-review-start${sfx}`);
      const reviewPrompt =
        `Goal: ${payload.goal}\n` +
        ownerIntentBlock +
        `\nDiff stat in worktree ${workDir}:\n${verify.diffStat}\n\n` +
        `Inspect the git diff in ${workDir} against the goal, Owner Intent above, and design-principles.md. ` +
        `Do not edit files. Begin your reply with VERDICT: PASS or VERDICT: FAIL.`;

      reviews = yield* runAll<{ name: string; verdict: string; text: string }>(
        payload,
        seats.reviewers.map((r) =>
          Effect.gen(function* () {
            const res = yield* agent(`diff-review-${r.name}${sfx}`, {
              project: payload.project,
              model: modelOf(r),
              title: `Diff review (${r.name}): ${payload.name}`,
              brief: `Seat: Reviewer — ${r.label}\nBar: ${payload.project} = ${payload.bar}\n\n${reviewPrompt}`,
              timeout: "15 minutes",
            });
            const text = String(res?.value ?? "").trim();
            return { name: r.name, verdict: parseVerdict(text), text };
          }),
        ),
      );
      const allPassed = reviews.every((r) => r.verdict === "pass");
      const willFix = !allPassed && fixRounds < MAX_FIX_ROUNDS;
      yield* step(
        `log-review${sfx}`,
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendStageLog(payload.name, "diff-review", allPassed ? "completed" : willFix ? "review-failed:fixing" : "review-failed", Date.now() - reviewMark.startedAtMs, { fix_rounds: fixRounds });
          return { ok: true };
        }),
      );
      if (allPassed) {
        finalOutcome = "completed";
        break;
      }
      if (!willFix) {
        finalOutcome = "review-failed";
        break;
      }
      const n = fixRounds + 1;
      const findings = reviews.filter((r) => r.verdict !== "pass").map((r) => `${r.name}:\n${r.text}`).join("\n\n");
      const fixed = yield* fixAgent(`fix-review-f${n}`, `Fix review findings: ${payload.name}`, `Fix what the diff review found. Do not change what already passes.\n\n${findings}`);
      fixRounds = n;
      implSummary += ` | fix ${n}: ${String(fixed?.value ?? "").slice(0, 120)}`;
    }

    // Only a run that completes writes the record merge-gate needs. Before it is written the vouched file and the owner comments are checked once more.
    let recordFile = "";
    let closeoutShartifactId = "";
    if (finalOutcome === "completed") {
      if (vouchFile) {
        const fin = yield* vouchRecheck("vouch-recheck-final");
        if (!fin.ok) return yield* endWith("vouch-failed", fin.detail, workDir, wt.branch);
      }
      // Lock 3: a closeout reaches shartifacts only vouched. The file must pass `vouch verify` at sign-off here, and `shartifact-publish --sign-off` checks it again and publishes its own bytes.
      // A failed publish ends the run: there is no draft fallback for a sign-off document.
      if (closeoutFile) {
        const closeout = yield* step(
          "closeout-publish",
          { returns: Schema.Struct({ ok: Schema.Boolean, outcome: Schema.String, detail: Schema.String, id: Schema.String }) },
          Effect.gen(function* () {
            const t0 = Date.now();
            return yield* Effect.promise(async () => {
              const no = (outcome: string, detail: string, status: string) => {
                appendStageLog(payload.name, "closeout-publish", status, Date.now() - t0, { path: closeoutFile });
                return { ok: false, outcome, detail, id: "" };
              };
              if (!(await verifyVouchSignOff(closeoutFile))) return no("vouch-failed", `closeout file ${closeoutFile} does not pass vouch verify at level sign-off`, "vouch-failed");
              const page = await publishShartifact(["--title", `Closeout: ${payload.name}`, "--sign-off", closeoutFile]);
              if (!page.id) return no("shartifact-publish-failed", `the closeout could not be published on shartifacts (${page.status}); nothing was recorded`, `failed:${page.status}`);
              // Watched under the repo and, when the run works in a separate worktree, under that too: each has its own git toplevel, and the agent's inject looks up its own.
              const watchRepo = await watchShartifact(page.id, repoPath);
              const watchTree = workDir && path.resolve(workDir) !== path.resolve(repoPath) ? await watchShartifact(page.id, workDir) : watchRepo;
              const watch = watchRepo === "watching" ? watchTree : watchRepo;
              appendStageLog(payload.name, "closeout-publish", "published", Date.now() - t0, { path: closeoutFile, shartifact: page.id, watch, url: page.url });
              return { ok: true, outcome: "published", detail: page.url, id: page.id };
            });
          }),
        );
        if (!closeout.ok) return yield* endWith(closeout.outcome, closeout.detail, workDir, wt.branch);
        closeoutShartifactId = closeout.id;
        addShartifactId(closeout.id);
      }
      if (hasCommentTargets()) {
        const cs = yield* commentGate("comment-sync-final");
        if (cs.code === 1) return yield* endWith("comments-unread", `Unread owner comments arrived during the run: read and ack them, then rerun.\n${cs.detail}`, workDir, wt.branch);
        if (cs.code !== 0) return yield* endWith("comment-sync-failed", `comment-sync could not check the comments: ${cs.detail}`, workDir, wt.branch);
      }
      const written = yield* step(
        "write-change-record",
        { returns: Schema.Struct({ ok: Schema.Boolean, path: Schema.String, detail: Schema.String }) },
        Effect.gen(function* () {
          const file = changeRecordPath(payload.name);
          const record = {
            schema: 1,
            name: payload.name,
            outcome: "completed",
            head,
            baseSha,
            branch: wt.branch,
            worktreePath: workDir,
            reviews: reviews.map((r) => ({ name: r.name, verdict: r.verdict, text: r.text.slice(0, 8000) })),
            checkin,
            fixRounds,
            intentFile: vouchFile,
            intentSha,
            intentOverride,
            closeoutFile,
            closeoutShartifactId,
            intentShartifactId: artifact.id,
            planeItem: planeItem || null,
            utc: new Date().toISOString(),
          };
          try {
            fs.mkdirSync(path.dirname(file), { recursive: true });
            const tmp = `${file}.${process.pid}.${Date.now()}.tmp`;
            fs.writeFileSync(tmp, JSON.stringify(record, null, 1) + "\n", "utf8");
            fs.renameSync(tmp, file);
            appendStageLog(payload.name, "change-record", "written", undefined, { path: file, head });
            return { ok: true, path: file, detail: "written" };
          } catch (err) {
            appendStageLog(payload.name, "change-record", "failed");
            return { ok: false, path: "", detail: String(err).slice(0, 200) };
          }
        }),
      );
      if (!written.ok) return yield* endWith("record-failed", `The change record could not be written: ${written.detail}`, workDir, wt.branch);
      recordFile = written.path;
    }

    yield* step(
      "record-completion",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendStageLog(payload.name, "end", finalOutcome);
        return { ok: true };
      }),
    );

    const summary =
      `Worktree: ${workDir} (${wt.branch}) | ` +
      `Impl: ${implSummary.slice(0, 180)} | ` +
      reviews.map((r) => `${r.name}: ${r.text.slice(0, 180)}`).join(" | ") +
      (recordFile ? ` | Change record: ${recordFile}` : "");
    return yield* finish(payload, { name: payload.name, outcome: finalOutcome, worktreePath: workDir, branch: wt.branch, summary });
  }),
);
